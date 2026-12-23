"""Admin API endpoints for the Voices speaker cataloguing and review UI."""

from __future__ import annotations

import json
import logging
import math
import os
import threading
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Any, NamedTuple, cast
from urllib.parse import quote

import flask
from flask import Blueprint, jsonify, request
from sqlalchemy import func, text
from sqlalchemy.orm import defer, load_only

from app.auth.guards import require_admin
from app.cut_stats import rebuild_recorded_windows
from app.extensions import db
from app.failure_explainer import complete_chat
from app.models import (
    Feed,
    Identification,
    Post,
    SpeakerIdentity,
    SpeakerVoiceprint,
    TranscriptSegment,
)
from app.routes.post_stats_utils import merge_time_windows, parse_time_windows
from app.runtime_config import config as runtime_config
from app.voice_name_guess import GUESS_MAX_TOKENS, guess_speaker_name
from app.writer.client import writer_client
from podcast_processor.audio_processor import AudioProcessor
from podcast_processor.voiceprints import (
    UnknownClusterNode,
    UnknownVoiceGroup,
    default_unknown_group_centroid_floor,
    default_unknown_group_threshold,
    group_unknown_voiceprints,
    run_matching_all,
    select_speaker_clips,
    unpack_embedding,
)

logger = logging.getLogger("global_logger")

voices_bp = Blueprint("voices", __name__)


_SQL_IN_CHUNK_SIZE = 500
_CLIP_CANDIDATE_SQL_LIMIT = 25
_APPEARANCE_STATUS_RANK = {"verified": 0, "auto": 1}

# The catalogue and the review queue are separate requests that group the same
# unknown voiceprints; keep the latest results keyed by what they depend on.
_UNKNOWN_GROUP_CACHE_SIZE = 4
_unknown_group_cache: dict[tuple[Any, ...], list[UnknownVoiceGroup]] = {}
_unknown_group_cache_lock = threading.Lock()


def _chunked_ints(values: set[int] | Sequence[int], size: int = _SQL_IN_CHUNK_SIZE):
    items = sorted(values)
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _talk_seconds_by_post_label(
    post_ids: set[int],
) -> dict[tuple[int, str], float]:
    if not post_ids:
        return {}
    totals: dict[tuple[int, str], float] = {}
    for batch in _chunked_ints(post_ids):
        rows = (
            db.session.query(
                TranscriptSegment.post_id,
                TranscriptSegment.speaker_label,
                func.sum(TranscriptSegment.end_time - TranscriptSegment.start_time),
            )
            .filter(
                TranscriptSegment.post_id.in_(batch),
                TranscriptSegment.speaker_label.isnot(None),
                TranscriptSegment.end_time > TranscriptSegment.start_time,
            )
            .group_by(TranscriptSegment.post_id, TranscriptSegment.speaker_label)
            .all()
        )
        for post_id, label, seconds in rows:
            if isinstance(label, str) and label.strip() and seconds is not None:
                totals[(int(post_id), label.strip())] = round(float(seconds), 1)
    return totals


def _transcript_end_by_post(post_ids: set[int]) -> dict[int, float]:
    if not post_ids:
        return {}
    ends: dict[int, float] = {}
    for batch in _chunked_ints(post_ids):
        rows = (
            db.session.query(
                TranscriptSegment.post_id,
                func.max(TranscriptSegment.end_time),
            )
            .filter(TranscriptSegment.post_id.in_(batch))
            .group_by(TranscriptSegment.post_id)
            .all()
        )
        for post_id, max_end in rows:
            if max_end is not None:
                ends[int(post_id)] = float(max_end)
    return ends


def _serialize_appearance(
    vp: SpeakerVoiceprint,
    post: Post,
    feed: Feed,
    talk_seconds_map: dict[tuple[int, str], float],
) -> dict[str, Any]:
    label = vp.speaker_label.strip()
    talk_seconds = talk_seconds_map.get((int(post.id), label))
    if talk_seconds is None and vp.clean_seconds is not None:
        talk_seconds = round(float(vp.clean_seconds), 1)
    return {
        "voiceprint_id": int(vp.id),
        "post_id": int(post.id),
        "post_guid": post.guid,
        "post_title": post.title,
        "release_date": post.release_date.isoformat() if post.release_date else None,
        "feed_id": int(feed.id),
        "feed_title": feed.title,
        "speaker_label": label,
        "talk_seconds": talk_seconds if talk_seconds is not None else 0.0,
        "match_score": (
            round(float(vp.match_score), 3) if vp.match_score is not None else None
        ),
        "match_status": vp.match_status,
        "source": vp.source,
        "model": vp.model,
        "space": vp.space,
    }


class _UnknownInput(NamedTuple):
    id: int
    post_id: int
    speaker_label: str
    space: str
    dim: int
    embedding: bytes


def _load_unknown_inputs() -> tuple[_UnknownInput, ...]:
    vp = SpeakerVoiceprint
    rows = (
        db.session.query(
            vp.id, vp.post_id, vp.speaker_label, vp.space, vp.dim, vp.embedding
        )
        .join(Post, vp.post_id == Post.id)
        .join(Feed, Post.feed_id == Feed.id)
        .filter((vp.match_status == "unknown") | vp.match_status.is_(None))
        .order_by(vp.id)
    )
    return tuple(_UnknownInput(*row) for row in rows)


def _unknown_cluster_nodes(rows: Sequence[_UnknownInput]) -> list[UnknownClusterNode]:
    nodes: list[UnknownClusterNode] = []
    for vp in rows:
        try:
            vec = unpack_embedding(vp.embedding, int(vp.dim))
        except ValueError:
            continue
        nodes.append(
            UnknownClusterNode(
                voiceprint_id=int(vp.id),
                post_id=int(vp.post_id),
                speaker_label=vp.speaker_label.strip(),
                space=vp.space,
                dim=int(vp.dim),
                vector=vec,
            )
        )
    return nodes


def _group_unknown(
    rows: tuple[_UnknownInput, ...],
    threshold: float,
) -> list[UnknownVoiceGroup]:
    """Group unknown voiceprints, in the Rust sidecar when available."""
    centroid_floor = default_unknown_group_centroid_floor()
    cache_key = (threshold, centroid_floor, rows)
    # Concurrent first loads should only launch one sidecar for this snapshot.
    with _unknown_group_cache_lock:
        cached = _unknown_group_cache.get(cache_key)
        if cached is not None:
            return cached

        groups = _rust_group_unknown(threshold, centroid_floor)
        # The sidecar reads the database separately; if a backfill changed the
        # unknown set since `rows` were loaded, its groups could hold voiceprints
        # this response never shows, so group the loaded rows instead.
        loaded_ids = {
            vp.id for vp in rows if vp.dim > 0 and len(vp.embedding) == vp.dim * 4
        }
        post_by_id = {vp.id: vp.post_id for vp in rows}
        if (
            groups is None
            or {vp_id for group in groups for vp_id in group.voiceprint_ids}
            != loaded_ids
            or any(
                len({post_by_id[vp_id] for vp_id in group.voiceprint_ids})
                != len(group.voiceprint_ids)
                for group in groups
            )
        ):
            groups = group_unknown_voiceprints(
                _unknown_cluster_nodes(rows),
                threshold=threshold,
                centroid_floor=centroid_floor,
            )
        if len(_unknown_group_cache) >= _UNKNOWN_GROUP_CACHE_SIZE:
            _unknown_group_cache.pop(next(iter(_unknown_group_cache)))
        _unknown_group_cache[cache_key] = groups
    return groups


def _rust_group_unknown(
    threshold: float, centroid_floor: float
) -> list[UnknownVoiceGroup] | None:
    from shared.rust_sidecar import try_group_unknown_voiceprints

    database = db.engine.url.database
    if not database or database == ":memory:":
        return None
    payload = try_group_unknown_voiceprints(
        db_path=Path(database), threshold=threshold, centroid_floor=centroid_floor
    )
    if payload is None:
        return None
    return [
        UnknownVoiceGroup(
            group_number=int(item["group_number"]),
            space=str(item["space"]),
            voiceprint_ids=tuple(int(v) for v in item["voiceprint_ids"]),
            post_ids=tuple(int(p) for p in item["post_ids"]),
        )
        for item in payload
    ]


def _appearance_voiceprint_ids(
    rows: Sequence[tuple[SpeakerVoiceprint, Post, Feed, SpeakerIdentity | None]],
) -> set[int]:
    """One named voiceprint per post and speaker label.

    A label can have rows from several embedding models; pick one with the
    same precedence as the post stats resolver so each appearance counts once.
    """
    best: dict[tuple[int, str], tuple[tuple[int, int, float, int], int]] = {}
    for vp, _post, _feed, identity in rows:
        if identity is None or vp.match_status not in _APPEARANCE_STATUS_RANK:
            continue
        key = (int(vp.post_id), str(vp.speaker_label).strip())
        score = vp.match_score
        rank = (
            _APPEARANCE_STATUS_RANK[vp.match_status],
            1 if score is None else 0,
            -float(score) if score is not None else 0.0,
            -int(vp.id),
        )
        if key not in best or rank < best[key][0]:
            best[key] = (rank, int(vp.id))
    return {vp_id for _, vp_id in best.values()}


def _load_voiceprint_rows(
    *, ids: set[int] | None = None, with_clips: bool = False
) -> list[tuple[SpeakerVoiceprint, Post, Feed, SpeakerIdentity | None]]:
    query = (
        db.session.query(SpeakerVoiceprint, Post, Feed, SpeakerIdentity)
        .join(Post, SpeakerVoiceprint.post_id == Post.id)
        .join(Feed, Post.feed_id == Feed.id)
        .outerjoin(SpeakerIdentity, SpeakerVoiceprint.identity_id == SpeakerIdentity.id)
        .options(
            defer(Post.transcript_word_timestamps)
            if with_clips
            else load_only(Post.id, Post.guid, Post.title, Post.release_date),
            load_only(Feed.id, Feed.title),
        )
        .order_by(
            Post.release_date.desc(),
            SpeakerVoiceprint.post_id.desc(),
            SpeakerVoiceprint.id.asc(),
        )
    )
    if ids is None:
        rows = query.filter(
            SpeakerVoiceprint.match_status.in_(("verified", "auto"))
        ).all()
    else:
        rows = [
            row
            for batch in _chunked_ints(ids)
            for row in query.filter(SpeakerVoiceprint.id.in_(batch)).all()
        ]
    return [(row[0], row[1], row[2], row[3]) for row in rows]


def _parse_stored_removed_windows(raw: Any) -> list[tuple[float, float]] | None:
    """Parse ``post.removed_ad_windows`` when present (even if original duration is unset)."""
    if raw is None or not isinstance(raw, list):
        return None
    windows: list[tuple[float, float]] = []
    for item in raw:
        try:
            start, end = float(item[0]), float(item[1])
        except TypeError, ValueError, IndexError, KeyError:
            continue
        if end > start:
            windows.append((start, end))
    return windows


def _parse_chapter_removed_windows(raw: Any) -> list[tuple[float, float]] | None:
    """Parse ``post.chapter_data["chapters_removed"]`` for chapter-based removal."""
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except TypeError, ValueError:
        return None
    if not isinstance(data, dict) or "chapters_removed" not in data:
        return None
    return merge_time_windows(
        parse_time_windows(data["chapters_removed"]), gap_seconds=0.0
    )


def _estimate_original_duration_seconds(
    post: Post,
    segments: Sequence[TranscriptSegment] = (),
    *,
    transcript_end_override: float | None = None,
) -> float:
    if (
        post.original_duration_seconds is not None
        and post.original_duration_seconds > 0
    ):
        return float(post.original_duration_seconds)
    transcript_end = (
        float(transcript_end_override)
        if transcript_end_override is not None
        else max((float(seg.end_time) for seg in segments), default=0.0)
    )
    post_duration = float(post.duration or 0.0)
    return max(transcript_end, post_duration)


def _removed_windows_for_post(
    post: Post,
    segments: Sequence[TranscriptSegment] = (),
    audio_processor: AudioProcessor | None = None,
    *,
    transcript_end_override: float | None = None,
) -> list[tuple[float, float]]:
    stored = _parse_stored_removed_windows(post.removed_ad_windows)
    if stored is not None:
        return stored

    chapter_cuts = _parse_chapter_removed_windows(post.chapter_data)
    if chapter_cuts is not None:
        return chapter_cuts

    original_seconds = _estimate_original_duration_seconds(
        post, segments, transcript_end_override=transcript_end_override
    )
    if original_seconds <= 0:
        return []

    processor = audio_processor or AudioProcessor(
        config=runtime_config,
        logger=logger,
        db_session=db.session,
    )
    return rebuild_recorded_windows(
        post,
        processor,
        runtime_config,
        original_seconds,
    )


def _load_non_ad_candidate_segments(
    post_id: int,
    speaker_label: str,
    *,
    limit: int = _CLIP_CANDIDATE_SQL_LIMIT,
) -> list[TranscriptSegment]:
    """Fetch only the longest non-ad candidate segments for one (post_id, speaker_label).

    Uses ``NOT EXISTS`` against ``identification`` so no large ``IN (...)``
    bind-variable list is ever built, even on posts with tens of thousands of
    transcript segments. If the longest single segment is shorter than 6s, also
    fetches up to 4 following consecutive turns around the top candidates so
    short consecutive sentences can still be coalesced into 6-10s clips.
    """
    non_ad_clause = (
        ~db.session.query(Identification.id)
        .filter(
            Identification.transcript_segment_id == TranscriptSegment.id,
            Identification.label == "ad",
        )
        .exists()
    )
    longest = (
        db.session.query(TranscriptSegment)
        .filter(
            TranscriptSegment.post_id == post_id,
            TranscriptSegment.speaker_label == speaker_label,
            TranscriptSegment.end_time > TranscriptSegment.start_time,
            non_ad_clause,
        )
        .order_by((TranscriptSegment.end_time - TranscriptSegment.start_time).desc())
        .limit(limit)
        .all()
    )
    if not longest:
        return []

    max_single_len = max(float(s.end_time) - float(s.start_time) for s in longest)
    if max_single_len >= 6.0:
        return longest

    by_id: dict[int, TranscriptSegment] = {int(seg.id): seg for seg in longest}
    for seed in longest[:3]:
        seq = int(seed.sequence_num)
        neighbors = (
            db.session.query(TranscriptSegment)
            .filter(
                TranscriptSegment.post_id == post_id,
                TranscriptSegment.speaker_label == speaker_label,
                TranscriptSegment.sequence_num > seq,
                TranscriptSegment.sequence_num <= seq + 4,
                TranscriptSegment.end_time > TranscriptSegment.start_time,
                non_ad_clause,
            )
            .order_by(TranscriptSegment.sequence_num.asc())
            .all()
        )
        for neighbor in neighbors:
            by_id[int(neighbor.id)] = neighbor
    return list(by_id.values())


def _clips_for_group_appearances(
    group_rows: Sequence[tuple[SpeakerVoiceprint, Post, Feed]],
    transcript_ends_by_post: dict[int, float],
    removed_windows_cache: dict[int, list[tuple[float, float]]],
    max_clips: int = 3,
    audio_processor: AudioProcessor | None = None,
) -> list[dict[str, Any]]:
    # Prioritize appearances whose processed audio exists on disk so multi-episode
    # groups only query the minimum number of episodes needed to collect max_clips.
    prioritized = sorted(
        group_rows,
        key=lambda item: (
            not bool(
                item[1].processed_audio_path
                and Path(item[1].processed_audio_path).is_file()
            ),
            int(item[0].id),
        ),
    )

    per_appearance: list[list[dict[str, Any]]] = []
    max_appearances_to_probe = max(max_clips * 2, 3)
    for vp, post, feed in prioritized:
        if len(per_appearance) >= max_appearances_to_probe:
            break
        post_id = int(post.id)
        label = vp.speaker_label.strip()
        segs = _load_non_ad_candidate_segments(post_id, label)
        if not segs:
            continue
        if post_id not in removed_windows_cache:
            removed_windows_cache[post_id] = _removed_windows_for_post(
                post,
                audio_processor=audio_processor,
                transcript_end_override=transcript_ends_by_post.get(post_id, 0.0),
            )
        removed_windows = removed_windows_cache[post_id]
        clips = select_speaker_clips(
            segs,
            label,
            ad_segment_ids=set(),
            removed_windows=removed_windows,
            max_clips=max_clips,
        )
        if not clips:
            continue
        audio_available = bool(
            post.processed_audio_path and Path(post.processed_audio_path).is_file()
        )
        audio_url = (
            f"/api/posts/{quote(post.guid, safe='/')}/audio?feed_id={int(feed.id)}"
        )
        per_appearance.append(
            [
                {
                    "post_id": post_id,
                    "post_guid": post.guid,
                    "post_title": post.title,
                    "feed_title": feed.title,
                    "speaker_label": label,
                    "original_start": clip.original_start,
                    "original_end": clip.original_end,
                    "processed_start": clip.processed_start,
                    "processed_end": clip.processed_end,
                    "duration_seconds": clip.duration_seconds,
                    "text": clip.text,
                    "audio_url": audio_url,
                    "audio_available": audio_available,
                }
                for clip in clips
            ]
        )

    # Round-robin across appearances so multi-episode groups sample different episodes.
    selected: list[dict[str, Any]] = []
    round_idx = 0
    while len(selected) < max_clips:
        added_this_round = False
        for clip_list in per_appearance:
            if round_idx < len(clip_list):
                selected.append(clip_list[round_idx])
                added_this_round = True
                if len(selected) >= max_clips:
                    break
        if not added_this_round:
            break
        round_idx += 1
    return selected


def _parse_optional_int_arg(name: str) -> tuple[int | None, flask.Response | None]:
    raw = request.args.get(name)
    if raw is None or not raw.strip():
        return None, None
    try:
        return int(raw.strip()), None
    except ValueError:
        return None, flask.make_response(
            jsonify({"error": f"Invalid {name} parameter."}), 400
        )


def _parse_threshold_arg() -> tuple[float, flask.Response | None]:
    raw = request.args.get("threshold")
    if raw is None or not raw.strip():
        return default_unknown_group_threshold(), None
    try:
        value = float(raw.strip())
    except ValueError:
        return 0.0, flask.make_response(
            jsonify({"error": "Invalid threshold parameter."}), 400
        )
    if not (-1.0 <= value <= 1.0):
        return 0.0, flask.make_response(
            jsonify({"error": "threshold must be between -1.0 and 1.0."}), 400
        )
    return value, None


def _review_ids() -> list[int]:
    return [
        vp_id
        for (vp_id,) in (
            db.session.query(SpeakerVoiceprint.id)
            .join(Post, SpeakerVoiceprint.post_id == Post.id)
            .join(Feed, Post.feed_id == Feed.id)
            .filter(SpeakerVoiceprint.match_status == "review")
            .order_by(Post.release_date.desc(), Post.id.desc(), SpeakerVoiceprint.id)
        )
    ]


def _held_ids() -> list[int]:
    return [
        vp_id
        for (vp_id,) in (
            db.session.query(SpeakerVoiceprint.id)
            .join(Post, SpeakerVoiceprint.post_id == Post.id)
            .join(Feed, Post.feed_id == Feed.id)
            .filter(SpeakerVoiceprint.match_status == "held")
            .order_by(Post.release_date.desc(), Post.id.desc(), SpeakerVoiceprint.id)
        )
    ]


QUEUE_SECTIONS = (
    "suggestions",
    "low_confidence",
    "held",
    "recurring",
    "guests",
    "short",
)
DEFAULT_SUGGESTION_MIN_SCORE = 0.70
DEFAULT_SUGGESTION_MIN_LEAD = 0.10
_GUEST_MIN_TALK_SECONDS = 300.0
_QUEUE_SECTIONS_CACHE_SIZE = 4


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError:
        return default
    return value if math.isfinite(value) else default


def suggestion_min_score() -> float:
    return _env_float("VOICEPRINT_SUGGESTION_MIN_SCORE", DEFAULT_SUGGESTION_MIN_SCORE)


def suggestion_min_lead() -> float:
    return _env_float("VOICEPRINT_SUGGESTION_MIN_LEAD", DEFAULT_SUGGESTION_MIN_LEAD)


DEFAULT_REVIEW_MIN_TALK_SECONDS = 60.0


def review_min_talk_seconds() -> float:
    """Voices with less total talk than this go to Short voices, not the default view."""
    return _env_float(
        "VOICEPRINT_REVIEW_MIN_TALK_SECONDS", DEFAULT_REVIEW_MIN_TALK_SECONDS
    )


class _QueueSections(NamedTuple):
    """Review-queue membership: voiceprint ids, or unknown groups for group sections."""

    sections: dict[str, tuple[Any, ...]]
    feeds_by_voiceprint: dict[int, int]
    unknown_voiceprint_count: int


_queue_sections_cache: dict[tuple[Any, ...], _QueueSections] = {}
_queue_sections_lock = threading.Lock()


def _unit(vec: Sequence[float]) -> list[float] | None:
    norm = math.sqrt(sum(x * x for x in vec))
    if norm <= 0.0 or not math.isfinite(norm):
        return None
    return [x / norm for x in vec]


def _identity_centroids(
    rows: Sequence[Any],
) -> dict[tuple[str, int], list[tuple[int, list[float]]]]:
    """Normalised mean of each identity's verified and auto voiceprints, per space."""
    sums: dict[tuple[str, int, int], list[float]] = {}
    for row in rows:
        if row.match_status not in _APPEARANCE_STATUS_RANK or row.identity_id is None:
            continue
        vec = _decode_unit(row)
        if vec is None:
            continue
        total = sums.setdefault(
            (row.space, len(vec), int(row.identity_id)), [0.0] * len(vec)
        )
        for i, x in enumerate(vec):
            total[i] += x
    by_space: dict[tuple[str, int], list[tuple[int, list[float]]]] = defaultdict(list)
    for (space, dim, identity_id), total in sums.items():
        centroid = _unit(total)
        if centroid is not None:
            by_space[(space, dim)].append((identity_id, centroid))
    return by_space


def _decode_unit(row: Any) -> list[float] | None:
    try:
        return _unit(unpack_embedding(row.embedding, int(row.dim)))
    except ValueError:
        return None


def _is_suggestion(
    row: Any,
    centroids: dict[tuple[str, int], list[tuple[int, list[float]]]],
    min_score: float,
    min_lead: float,
) -> bool:
    if row.identity_id is None or row.match_score is None:
        return False
    if round(float(row.match_score), 6) < min_score:
        return False
    vec = _decode_unit(row)
    if vec is None:
        return False
    candidates = centroids.get((row.space, len(vec)), [])
    own = next((c for i, c in candidates if i == int(row.identity_id)), None)
    if own is None:
        return True
    others = [
        sum(a * b for a, b in zip(vec, c, strict=True))
        for i, c in candidates
        if i != int(row.identity_id)
    ]
    if not others:
        return True
    lead = sum(a * b for a, b in zip(vec, own, strict=True)) - max(others)
    return round(lead, 6) >= min_lead


def _voiceprint_talk_seconds(ids: set[int]) -> dict[int, float]:
    """Talk seconds per voiceprint, as the cards show it (clean seconds as fallback)."""
    vp = SpeakerVoiceprint
    meta: dict[int, tuple[int, str, float | None]] = {}
    for batch in _chunked_ints(ids):
        for vp_id, post_id, label, clean in db.session.query(
            vp.id, vp.post_id, vp.speaker_label, vp.clean_seconds
        ).filter(vp.id.in_(batch)):
            meta[int(vp_id)] = (int(post_id), label.strip(), clean)
    talk_map = _talk_seconds_by_post_label({post_id for post_id, _, _ in meta.values()})
    talk: dict[int, float] = {}
    for vp_id, (post_id, label, clean) in meta.items():
        seconds = talk_map.get((post_id, label))
        if seconds is None and clean is not None:
            seconds = float(clean)
        talk[vp_id] = seconds or 0.0
    return talk


def _group_talk_seconds(
    groups: Sequence[UnknownVoiceGroup],
) -> dict[int, float]:
    """Total talk seconds per group number, as the cards show it."""
    talk = _voiceprint_talk_seconds(
        {vp_id for group in groups for vp_id in group.voiceprint_ids}
    )
    return {
        group.group_number: sum(talk.get(vp_id, 0.0) for vp_id in group.voiceprint_ids)
        for group in groups
    }


def _held_as_groups(vp_ids: Sequence[int]) -> list[UnknownVoiceGroup]:
    """Short held voices sit with the other short voices, one voice per entry."""
    if not vp_ids:
        return []
    vp = SpeakerVoiceprint
    rows = {
        int(i): (int(post_id), space)
        for i, post_id, space in db.session.query(vp.id, vp.post_id, vp.space).filter(
            vp.id.in_(list(vp_ids))
        )
    }
    return [
        UnknownVoiceGroup(
            group_number=i,
            space=rows[i][1],
            voiceprint_ids=(i,),
            post_ids=(rows[i][0],),
        )
        for i in vp_ids
        if i in rows
    ]


def _compute_queue_sections(threshold: float) -> _QueueSections:
    vp = SpeakerVoiceprint
    min_score = suggestion_min_score()
    min_lead = suggestion_min_lead()
    rows = (
        db.session.query(
            vp.id,
            vp.identity_id,
            vp.match_status,
            vp.match_score,
            vp.space,
            vp.dim,
            vp.embedding,
            Post.feed_id,
        )
        .join(Post, vp.post_id == Post.id)
        .join(Feed, Post.feed_id == Feed.id)
        .filter(vp.match_status.in_(("verified", "auto", "review", "held")))
        .all()
    )
    centroids = _identity_centroids(rows)
    min_talk = review_min_talk_seconds()
    held_all = _held_ids()
    voice_talk = _voiceprint_talk_seconds(
        {int(r.id) for r in rows if r.match_status == "review"} | set(held_all)
    )
    review_order = {vp_id: i for i, vp_id in enumerate(_review_ids())}
    suggestions: list[int] = []
    low_confidence: list[int] = []
    # Most likely matches first; newest episode breaks ties.
    for row in sorted(
        (r for r in rows if r.match_status == "review"),
        key=lambda r: (
            -float(r.match_score or 0.0),
            review_order.get(int(r.id), len(review_order)),
        ),
    ):
        target = (
            suggestions
            if voice_talk.get(int(row.id), 0.0) >= min_talk
            and _is_suggestion(row, centroids, min_score, min_lead)
            else low_confidence
        )
        target.append(int(row.id))
    held = [i for i in held_all if voice_talk.get(i, 0.0) >= min_talk]
    held_short = _held_as_groups([i for i in held_all if i not in set(held)])

    unknown_inputs = _load_unknown_inputs()
    groups = _group_unknown(unknown_inputs, threshold)
    talk = _group_talk_seconds(groups)
    for group in held_short:
        talk[group.group_number] = voice_talk.get(group.voiceprint_ids[0], 0.0)
    # Under the floor in total, a voice is too little to name wherever it appears.
    long_enough = [g for g in groups if talk[g.group_number] >= min_talk]
    recurring = sorted(
        (g for g in long_enough if len(g.post_ids) >= 2),
        key=lambda g: -len(g.post_ids),
    )
    guests = sorted(
        (
            g
            for g in long_enough
            if len(g.post_ids) < 2 and talk[g.group_number] >= _GUEST_MIN_TALK_SECONDS
        ),
        key=lambda g: -talk[g.group_number],
    )
    placed = {g.group_number for g in (*recurring, *guests)}
    short = sorted(
        [g for g in groups if g.group_number not in placed] + held_short,
        key=lambda g: -talk[g.group_number],
    )

    feeds_by_vp = {int(r.id): int(r.feed_id) for r in rows}
    unknown_ids = {i for g in groups for i in g.voiceprint_ids}
    for batch in _chunked_ints(unknown_ids):
        for vp_id, feed_id in (
            db.session.query(vp.id, Post.feed_id)
            .join(Post, vp.post_id == Post.id)
            .filter(vp.id.in_(batch))
        ):
            feeds_by_vp[int(vp_id)] = int(feed_id)
    return _QueueSections(
        sections={
            "suggestions": tuple(suggestions),
            "low_confidence": tuple(low_confidence),
            "held": tuple(held),
            "recurring": tuple(recurring),
            "guests": tuple(guests),
            "short": tuple(short),
        },
        feeds_by_voiceprint=feeds_by_vp,
        unknown_voiceprint_count=len(unknown_inputs),
    )


def _queue_sections(threshold: float) -> _QueueSections:
    key = (
        _catalogue_fingerprint(),
        threshold,
        default_unknown_group_centroid_floor(),
        suggestion_min_score(),
        suggestion_min_lead(),
        review_min_talk_seconds(),
    )
    with _queue_sections_lock:
        cached = _queue_sections_cache.get(key)
        if cached is None:
            cached = _compute_queue_sections(threshold)
            if len(_queue_sections_cache) >= _QUEUE_SECTIONS_CACHE_SIZE:
                _queue_sections_cache.pop(next(iter(_queue_sections_cache)))
            _queue_sections_cache[key] = cached
    return cached


def _section_items(
    sections: _QueueSections, name: str, feed_id: int | None
) -> list[Any]:
    items = sections.sections[name]
    if feed_id is None:
        return list(items)
    feeds = sections.feeds_by_voiceprint
    if name in ("suggestions", "low_confidence", "held"):
        return [i for i in items if feeds.get(i) == feed_id]
    return [g for g in items if any(feeds.get(i) == feed_id for i in g.voiceprint_ids)]


def _queue_feeds() -> list[dict[str, Any]]:
    rows = (
        db.session.query(Feed.id, Feed.title)
        .join(Post, Post.feed_id == Feed.id)
        .join(SpeakerVoiceprint, SpeakerVoiceprint.post_id == Post.id)
        .group_by(Feed.id, Feed.title)
        .all()
    )
    return sorted(
        ({"id": int(i), "title": t} for i, t in rows),
        key=lambda f: (f["title"] or "").lower(),
    )


@voices_bp.route("/api/voices", methods=["GET"])
def api_list_voices() -> flask.Response:
    """Catalogue view: every identity with its appearances, filterable by identity or feed."""
    _, auth_error = require_admin("view speaker voices")
    if auth_error is not None:
        return auth_error

    feed_id_filter, err = _parse_optional_int_arg("feed_id")
    if err is not None:
        return err
    identity_id_filter, err = _parse_optional_int_arg("identity_id")
    if err is not None:
        return err

    key = (
        feed_id_filter,
        identity_id_filter,
        default_unknown_group_threshold(),
        default_unknown_group_centroid_floor(),
        _catalogue_fingerprint(),
    )
    with _catalogue_cache_lock:
        body = _catalogue_cache.get(key)
    if body is None:
        payload = _rust_voices_catalogue(feed_id_filter, identity_id_filter)
        if payload is None:
            payload = _voices_catalogue_python(feed_id_filter, identity_id_filter)
        body = flask.jsonify(payload).get_data()
        with _catalogue_cache_lock:
            if len(_catalogue_cache) >= _CATALOGUE_CACHE_SIZE:
                _catalogue_cache.pop(next(iter(_catalogue_cache)))
            _catalogue_cache[key] = body
    return flask.Response(body, mimetype="application/json")


# Talk time sums over every transcript segment (about a million rows on a real
# library), so the catalogue is cached until a table it reads changes.
_CATALOGUE_CACHE_SIZE = 8
_catalogue_cache: dict[tuple[Any, ...], bytes] = {}
_catalogue_cache_lock = threading.Lock()


def _catalogue_fingerprint() -> tuple[Any, ...]:
    """Cheap summary of the rows the catalogue reads; any relevant write changes it."""
    queries = (
        "SELECT count(*), max(id), total(coalesce(identity_id, 0) * id),"
        " total(length(coalesce(match_status, '')) * id),"
        " total(coalesce(match_score, 0) * id), total(length(speaker_label) * id),"
        # Every rewrite of a row, its embedding included, stamps created_at. The
        # modulus keeps the exact microsecond sum within SQLite's integers.
        " sum((strftime('%s', created_at) * 1000000"
        " + CAST(substr(created_at, 21, 6) AS INTEGER)) % 1000000007)"
        " FROM speaker_voiceprint",
        "SELECT group_concat(id || ':' || name, '|') FROM speaker_identity",
        "SELECT group_concat(id || ':' || coalesce(title, ''), '|') FROM feed",
        "SELECT count(*), max(id), total(length(coalesce(title, '')) * id),"
        " total(coalesce(julianday(release_date), 0)) FROM post",
        "SELECT max(rowid) FROM transcript_segment",
    )
    return tuple(tuple(db.session.execute(text(sql)).one()) for sql in queries)


def _rust_voices_catalogue(
    feed_id_filter: int | None, identity_id_filter: int | None
) -> dict[str, Any] | None:
    from shared.rust_sidecar import try_render_voices_catalogue

    database = db.engine.url.database
    if not database or database == ":memory:":
        return None
    return try_render_voices_catalogue(
        db_path=Path(database),
        request={
            "feed_id": feed_id_filter,
            "identity_id": identity_id_filter,
            "threshold": default_unknown_group_threshold(),
            "centroid_floor": default_unknown_group_centroid_floor(),
        },
    )


def _voices_catalogue_python(
    feed_id_filter: int | None, identity_id_filter: int | None
) -> dict[str, Any]:
    rows = _load_voiceprint_rows()
    all_identities = (
        db.session.query(SpeakerIdentity).order_by(SpeakerIdentity.name.asc()).all()
    )
    appearance_ids = _appearance_voiceprint_ids(rows)
    post_ids = {
        int(post.id)
        for vp, post, feed, _ in rows
        if vp.id in appearance_ids
        and (feed_id_filter is None or feed.id == feed_id_filter)
        and (identity_id_filter is None or vp.identity_id == identity_id_filter)
    }
    talk_seconds_map = _talk_seconds_by_post_label(post_ids)

    appearances_by_identity: dict[int, list[dict[str, Any]]] = defaultdict(list)
    feed_stats: dict[int, dict[str, Any]] = {}
    unknown_inputs = _load_unknown_inputs()
    review_count = len(_review_ids())
    held_count = len(_held_ids())

    for vp, post, feed, identity in rows:
        if identity is None or int(vp.id) not in appearance_ids:
            continue
        if feed_id_filter is not None and int(feed.id) != feed_id_filter:
            continue
        if identity_id_filter is not None and int(identity.id) != identity_id_filter:
            continue

        appearance = _serialize_appearance(vp, post, feed, talk_seconds_map)
        appearances_by_identity[int(identity.id)].append(appearance)

        f_entry = feed_stats.setdefault(
            int(feed.id),
            {
                "id": int(feed.id),
                "title": feed.title,
                "voice_ids": set(),
                "appearance_count": 0,
            },
        )
        f_entry["voice_ids"].add(int(identity.id))
        f_entry["appearance_count"] += 1

    unknown_groups = _group_unknown(unknown_inputs, default_unknown_group_threshold())

    identities_payload: list[dict[str, Any]] = []
    for identity in all_identities:
        if identity_id_filter is not None and int(identity.id) != identity_id_filter:
            continue
        apps = appearances_by_identity.get(int(identity.id), [])
        if feed_id_filter is not None and not apps:
            continue
        feed_ids = {int(app["feed_id"]) for app in apps}
        total_talk = round(sum(float(app["talk_seconds"]) for app in apps), 1)
        identities_payload.append(
            {
                "id": int(identity.id),
                "name": identity.name,
                "created_at": (
                    identity.created_at.isoformat() if identity.created_at else None
                ),
                "appearance_count": len(apps),
                "feed_count": len(feed_ids),
                "total_talk_seconds": total_talk,
                "appearances": apps,
            }
        )

    feeds_payload = [
        {
            "id": entry["id"],
            "title": entry["title"],
            "voice_count": len(entry["voice_ids"]),
            "appearance_count": entry["appearance_count"],
        }
        for entry in sorted(feed_stats.values(), key=lambda f: f["title"].lower())
    ]

    return {
        "identities": identities_payload,
        "feeds": feeds_payload,
        "summary": {
            "identity_count": len(all_identities),
            "review_count": review_count,
            "held_count": held_count,
            "unknown_group_count": len(unknown_groups),
            "unknown_voiceprint_count": len(unknown_inputs),
        },
    }


class _QueueRequest(NamedTuple):
    threshold: float
    limit: int | None
    offset: int
    section: str | None
    feed_id: int | None
    sort: str = "score"


SUGGESTION_SORTS = ("score", "newest")


def _parse_queue_request() -> tuple[_QueueRequest | None, flask.Response | None]:
    threshold, err = _parse_threshold_arg()
    if err is not None:
        return None, err
    limit, err = _parse_optional_int_arg("limit")
    if err is not None:
        return None, err
    offset, err = _parse_optional_int_arg("offset")
    if err is not None:
        return None, err
    offset = offset or 0
    if (
        (limit is not None and not 1 <= limit <= 100)
        or offset < 0
        or (offset and limit is None)
    ):
        return None, flask.make_response(
            jsonify({"error": "Use limit 1–100 and a nonnegative offset."}), 400
        )
    section = request.args.get("section")
    if section is not None and section not in QUEUE_SECTIONS:
        return None, flask.make_response(
            jsonify({"error": "Invalid section parameter."}), 400
        )
    feed_id, err = _parse_optional_int_arg("feed_id")
    if err is not None:
        return None, err
    sort = request.args.get("sort", "score")
    if sort not in SUGGESTION_SORTS:
        return None, flask.make_response(
            jsonify({"error": "Invalid sort parameter."}), 400
        )
    return _QueueRequest(threshold, limit, offset, section, feed_id, sort), None


class _QueueSelection(NamedTuple):
    review_ids: list[int]
    held_ids: list[int]
    unknown_groups: list[UnknownVoiceGroup]
    review_count: int
    held_count: int
    group_count: int
    unknown_voiceprint_count: int
    counts: dict[str, int]


def _select_queue(req: _QueueRequest) -> _QueueSelection:
    """The review queue entries to render: one section, or today's flat paging."""
    limit, offset = req.limit, req.offset
    if req.section is None:
        review_ids = _review_ids()
        held_ids = _held_ids()
        unknown_inputs = _load_unknown_inputs()
        unknown_groups = _group_unknown(unknown_inputs, req.threshold)
        review_count = len(review_ids)
        held_count = len(held_ids)
        group_count = len(unknown_groups)
        if limit is not None:
            end = offset + limit
            review_ids = review_ids[offset:end]
            held_ids = held_ids[
                max(0, offset - review_count) : max(0, end - review_count)
            ]
            before_groups = review_count + held_count
            unknown_groups = unknown_groups[
                max(0, offset - before_groups) : max(0, end - before_groups)
            ]
        return _QueueSelection(
            review_ids,
            held_ids,
            unknown_groups,
            review_count,
            held_count,
            group_count,
            len(unknown_inputs),
            {},
        )

    queue = _queue_sections(req.threshold)
    counts = {
        name: len(_section_items(queue, name, req.feed_id)) for name in QUEUE_SECTIONS
    }
    items = _section_items(queue, req.section, req.feed_id)
    if req.sort == "newest" and req.section in ("suggestions", "low_confidence"):
        newest = {vp_id: i for i, vp_id in enumerate(_review_ids())}
        items = sorted(items, key=lambda vp_id: newest.get(vp_id, len(newest)))
    if limit is not None:
        items = items[offset : offset + limit]
    sizes = {name: len(queue.sections[name]) for name in QUEUE_SECTIONS}
    return _QueueSelection(
        items if req.section in ("suggestions", "low_confidence") else [],
        items if req.section == "held" else [],
        items if req.section in ("recurring", "guests", "short") else [],
        sizes["suggestions"] + sizes["low_confidence"],
        sizes["held"],
        sizes["recurring"] + sizes["guests"] + sizes["short"],
        queue.unknown_voiceprint_count,
        counts,
    )


@voices_bp.route("/api/voices/review-queue", methods=["GET"])
def api_voices_review_queue() -> flask.Response:
    """With limit, page suggestions, held voices, then unknown groups and defer clips to /clips.

    With section, page only that section and report every section's count.
    """
    _, auth_error = require_admin("review speaker voices")
    if auth_error is not None:
        return auth_error

    req, err = _parse_queue_request()
    if err is not None or req is None:
        return cast(flask.Response, err)
    limit, section, threshold = req.limit, req.section, req.threshold
    selection = _select_queue(req)
    review_ids, held_ids = selection.review_ids, selection.held_ids
    unknown_groups = selection.unknown_groups

    ids = set(review_ids) | set(held_ids)
    for group in unknown_groups:
        ids.update(group.voiceprint_ids)
    rows = _load_voiceprint_rows(ids=ids, with_clips=limit is None)
    by_vp_id = {int(row[0].id): row for row in rows}
    if (
        ids != by_vp_id.keys()
        or any(by_vp_id[i][0].match_status != "review" for i in review_ids)
        or any(by_vp_id[i][0].match_status != "held" for i in held_ids)
        or any(
            # Short held voices ride along in the short section.
            by_vp_id[i][0].match_status not in (None, "unknown", "held")
            for group in unknown_groups
            for i in group.voiceprint_ids
        )
    ):
        return flask.make_response(jsonify({"error": "Queue changed. Reload."}), 409)
    review_rows = [by_vp_id[i] for i in review_ids]
    held_rows = [by_vp_id[i] for i in held_ids]
    needed_post_ids = {int(post.id) for _, post, _, _ in rows}
    talk_seconds_map = _talk_seconds_by_post_label(needed_post_ids)
    if limit is None:
        transcript_ends_by_post = _transcript_end_by_post(needed_post_ids)
        removed_windows_cache: dict[int, list[tuple[float, float]]] = {}
        audio_processor = AudioProcessor(
            config=runtime_config, logger=logger, db_session=db.session
        )

    def card_clips(
        items: list[tuple[SpeakerVoiceprint, Post, Feed]],
    ) -> list[dict[str, Any]] | None:
        if limit is not None:
            return None
        return _clips_for_group_appearances(
            items,
            transcript_ends_by_post,
            removed_windows_cache,
            audio_processor=audio_processor,
        )

    review_cards: list[dict[str, Any]] = []
    for vp, post, feed, identity in review_rows:
        appearance = _serialize_appearance(vp, post, feed, talk_seconds_map)
        review_cards.append(
            {
                "card_id": f"review-{vp.id}",
                "kind": "review",
                "voiceprint_ids": [int(vp.id)],
                "suggested_identity_id": int(identity.id) if identity else None,
                "suggested_identity_name": identity.name if identity else None,
                "match_score": (
                    round(float(vp.match_score), 3)
                    if vp.match_score is not None
                    else None
                ),
                "space": vp.space,
                "episode_count": 1,
                "feed_count": 1,
                "appearances": [appearance],
                "clips": card_clips([(vp, post, feed)]),
            }
        )

    held_cards: list[dict[str, Any]] = [
        {
            "card_id": f"held-{vp.id}",
            "kind": "held",
            "voiceprint_ids": [int(vp.id)],
            "space": vp.space,
            "episode_count": 1,
            "feed_count": 1,
            "appearances": [_serialize_appearance(vp, post, feed, talk_seconds_map)],
            "clips": card_clips([(vp, post, feed)]),
        }
        for vp, post, feed, _identity in held_rows
    ]

    unknown_cards: list[dict[str, Any]] = []
    for group in unknown_groups:
        group_tuples: list[tuple[SpeakerVoiceprint, Post, Feed]] = []
        appearances: list[dict[str, Any]] = []
        feed_ids: set[int] = set()
        for vp_id in group.voiceprint_ids:
            vp, post, feed, _ = by_vp_id[vp_id]
            group_tuples.append((vp, post, feed))
            appearances.append(_serialize_appearance(vp, post, feed, talk_seconds_map))
            feed_ids.add(int(feed.id))

        unknown_cards.append(
            {
                "card_id": f"unknown-{group.group_number}",
                "group_number": group.group_number,
                "kind": "unknown_group",
                "voiceprint_ids": list(group.voiceprint_ids),
                "space": group.space,
                "episode_count": len(group.post_ids),
                "feed_count": len(feed_ids),
                "appearances": appearances,
                "clips": card_clips(group_tuples),
            }
        )

    identities = [
        {"id": int(item.id), "name": item.name}
        for item in db.session.query(SpeakerIdentity)
        .order_by(SpeakerIdentity.name.asc())
        .all()
    ]

    summary = {
        "identity_count": len(identities),
        "review_count": selection.review_count,
        "held_count": selection.held_count,
        "unknown_group_count": selection.group_count,
        "unknown_voiceprint_count": selection.unknown_voiceprint_count,
    }
    if section is not None:
        return flask.jsonify(
            {
                "section": section,
                "cards": review_cards or held_cards or unknown_cards,
                "counts": selection.counts,
                "summary": summary,
                "feeds": _queue_feeds(),
                "identities": identities,
                "threshold": threshold,
            }
        )

    return flask.jsonify(
        {
            "summary": summary,
            "review_cards": review_cards,
            "held_cards": held_cards,
            "unknown_groups": unknown_cards,
            "identities": identities,
            "threshold": threshold,
        }
    )


_CONFLICT_STATUSES = ("verified", "auto")
_SAME_POST_PREFIX = "same_post_conflict:"


def _parse_allow_same_post_ids(
    payload: dict[str, Any],
) -> tuple[list[int], flask.Response | None]:
    raw = payload.get("allow_same_post_ids")
    if raw is None:
        return [], None
    if not isinstance(raw, list) or any(
        type(item) is not int or item <= 0 for item in raw
    ):
        return [], flask.make_response(
            jsonify({"error": "allow_same_post_ids must be a list of integers."}), 400
        )
    return list(raw), None


def _conflict_response(
    voiceprint_ids_by_post: dict[int, set[int]], requested_ids: set[int]
) -> flask.Response:
    """The 409 body naming every voiceprint of each episode that would double up."""
    all_ids = {vp_id for ids in voiceprint_ids_by_post.values() for vp_id in ids}
    rows = _load_voiceprint_rows(ids=all_ids)
    talk_seconds_map = _talk_seconds_by_post_label(set(voiceprint_ids_by_post))
    by_post: dict[int, list[dict[str, Any]]] = defaultdict(list)
    posts: dict[int, tuple[Post, Feed]] = {}
    for vp, post, feed, identity in rows:
        appearance = _serialize_appearance(vp, post, feed, talk_seconds_map)
        appearance["identity_name"] = identity.name if identity else None
        appearance["requested"] = int(vp.id) in requested_ids
        by_post[int(post.id)].append(appearance)
        posts[int(post.id)] = (post, feed)
    conflicts = []
    for post_id in sorted(by_post):
        post, feed = posts[post_id]
        conflicts.append(
            {
                "post_id": post_id,
                "post_title": post.title,
                "feed_title": feed.title,
                "release_date": (
                    post.release_date.isoformat() if post.release_date else None
                ),
                "voiceprints": by_post[post_id],
            }
        )
    return flask.make_response(
        jsonify({"error": "same_post_conflict", "conflicts": conflicts}), 409
    )


def _same_post_conflict_ids(
    identity_id: int | None,
    requested: dict[int, tuple[int, str]],
    allowed: set[int],
) -> dict[int, set[int]]:
    """Posts where the identity would hold two labels, with the voiceprints involved.

    `requested` maps voiceprint id to (post_id, label) for rows about to take
    the identity; an identity that does not exist yet has no other rows.
    """
    post_ids = {post_id for post_id, _ in requested.values()} - allowed
    existing: dict[int, dict[int, str]] = defaultdict(dict)
    if identity_id is not None and post_ids:
        for batch in _chunked_ints(post_ids):
            for vp_id, post_id, label in db.session.query(
                SpeakerVoiceprint.id,
                SpeakerVoiceprint.post_id,
                SpeakerVoiceprint.speaker_label,
            ).filter(
                SpeakerVoiceprint.post_id.in_(batch),
                SpeakerVoiceprint.identity_id == identity_id,
                SpeakerVoiceprint.match_status.in_(_CONFLICT_STATUSES),
            ):
                existing[int(post_id)][int(vp_id)] = str(label).strip()
    for vp_id, (post_id, label) in requested.items():
        if post_id in post_ids:
            existing[post_id][vp_id] = label
    return {
        post_id: set(labels)
        for post_id, labels in existing.items()
        if post_id in post_ids and len(set(labels.values())) >= 2
    }


def _writer_conflict_response(
    error: str, requested_ids: set[int]
) -> flask.Response | None:
    """Map a writer same-post refusal to the 409 body, or None for other errors."""
    if not error.startswith(_SAME_POST_PREFIX):
        return None
    try:
        items = json.loads(error[len(_SAME_POST_PREFIX) :])
        wanted = {
            int(item["post_id"]): {str(label) for label in item["speaker_labels"]}
            for item in items
        }
    except TypeError, ValueError, KeyError:
        return None
    ids_by_post: dict[int, set[int]] = defaultdict(set)
    for batch in _chunked_ints(set(wanted)):
        for vp_id, post_id, label, status in db.session.query(
            SpeakerVoiceprint.id,
            SpeakerVoiceprint.post_id,
            SpeakerVoiceprint.speaker_label,
            SpeakerVoiceprint.match_status,
        ).filter(SpeakerVoiceprint.post_id.in_(batch)):
            if str(label).strip() in wanted[int(post_id)] and (
                status in _CONFLICT_STATUSES or int(vp_id) in requested_ids
            ):
                ids_by_post[int(post_id)].add(int(vp_id))
    return _conflict_response(ids_by_post, requested_ids)


def _are_voiceprint_ids(values: list[Any]) -> bool:
    return all(type(i) is int and 0 < i < 2**63 for i in values)


@voices_bp.route("/api/voices/assign", methods=["POST"])
def api_voices_assign() -> flask.Response:
    """Assign an identity name to one or more voiceprints as 'verified' and re-run matching."""
    _, auth_error = require_admin("assign speaker identities")
    if auth_error is not None:
        return auth_error

    payload = request.get_json(silent=True) or {}
    vp_ids = payload.get("voiceprint_ids")
    name = payload.get("name")
    if not isinstance(vp_ids, list) or not vp_ids:
        return flask.make_response(
            jsonify({"error": "voiceprint_ids must be a non-empty list."}), 400
        )
    if not _are_voiceprint_ids(vp_ids):
        return flask.make_response(
            jsonify({"error": "voiceprint_ids must be positive integers."}), 400
        )
    if not isinstance(name, str) or not name.strip():
        return flask.make_response(
            jsonify({"error": "name must be a non-empty string."}), 400
        )

    allow_ids, err = _parse_allow_same_post_ids(payload)
    if err is not None:
        return err
    clean_name = name.strip()

    requested_ids = set(vp_ids)
    requested = {
        int(vp_id): (int(post_id), str(label).strip())
        for vp_id, post_id, label in db.session.query(
            SpeakerVoiceprint.id,
            SpeakerVoiceprint.post_id,
            SpeakerVoiceprint.speaker_label,
        ).filter(SpeakerVoiceprint.id.in_(list(requested_ids)[:_SQL_IN_CHUNK_SIZE]))
    }
    if requested_ids == requested.keys():
        identity_id = (
            db.session.query(SpeakerIdentity.id)
            .filter(SpeakerIdentity.name == clean_name)
            .scalar()
        )
        conflicts = _same_post_conflict_ids(identity_id, requested, set(allow_ids))
        if conflicts:
            return _conflict_response(conflicts, requested_ids)

    res = writer_client.action(
        "assign_voiceprints_identity",
        {
            "voiceprint_ids": vp_ids,
            "identity_name": clean_name,
            "allow_same_post_ids": allow_ids,
        },
        wait=True,
    )
    if not res or not res.success:
        err_msg = str(getattr(res, "error", None) or "Failed to assign identity.")
        mapped = _writer_conflict_response(err_msg, requested_ids)
        if mapped is not None:
            return mapped
        return flask.make_response(jsonify({"error": err_msg}), 400)

    match_summary = run_matching_all(rematch_all=False, logger=logger)
    return flask.jsonify({**(res.data or {}), "match_summary": match_summary})


@voices_bp.route("/api/voices/reject", methods=["POST"])
def api_voices_reject() -> flask.Response:
    """Reject a 'review' identity suggestion ('not this person')."""
    _, auth_error = require_admin("reject speaker voice suggestions")
    if auth_error is not None:
        return auth_error

    payload = request.get_json(silent=True) or {}
    vp_ids = payload.get("voiceprint_ids")
    if not isinstance(vp_ids, list) or not vp_ids:
        return flask.make_response(
            jsonify({"error": "voiceprint_ids must be a non-empty list."}), 400
        )
    if not _are_voiceprint_ids(vp_ids):
        return flask.make_response(
            jsonify({"error": "voiceprint_ids must be positive integers."}), 400
        )

    res = writer_client.action(
        "reject_voiceprint_suggestion",
        {"voiceprint_ids": vp_ids},
        wait=True,
    )
    if not res or not res.success:
        return flask.make_response(
            jsonify({"error": getattr(res, "error", "Failed to reject suggestion.")}),
            400,
        )
    return flask.jsonify(res.data or {"updated": 0})


@voices_bp.route("/api/voices/hold", methods=["POST"])
def api_voices_hold() -> flask.Response:
    """Take a name off voiceprints and queue them for review as 'held'."""
    _, auth_error = require_admin("hold speaker voiceprints")
    if auth_error is not None:
        return auth_error

    payload = request.get_json(silent=True) or {}
    vp_ids = payload.get("voiceprint_ids")
    if not isinstance(vp_ids, list) or not vp_ids or not _are_voiceprint_ids(vp_ids):
        return flask.make_response(
            jsonify({"error": "voiceprint_ids must be a non-empty list of ids."}), 400
        )

    found = {
        int(vp_id): (identity_id, status)
        for batch in _chunked_ints(set(vp_ids))
        for vp_id, identity_id, status in db.session.query(
            SpeakerVoiceprint.id,
            SpeakerVoiceprint.identity_id,
            SpeakerVoiceprint.match_status,
        ).filter(SpeakerVoiceprint.id.in_(batch))
    }
    if any(vp_id not in found for vp_id in vp_ids):
        return flask.make_response(jsonify({"error": "Voiceprint not found."}), 404)

    res = writer_client.action(
        "hold_voiceprints",
        {
            "voiceprints": [
                {
                    "id": vp_id,
                    "expected_identity_id": found[vp_id][0],
                    "expected_status": found[vp_id][1] or "",
                }
                for vp_id in dict.fromkeys(vp_ids)
            ],
            "record_rejection": True,
        },
        wait=True,
    )
    if not res or not res.success:
        err_msg = str(getattr(res, "error", None) or "Failed to hold voiceprints.")
        status_code = 409 if err_msg.startswith("hold_mismatch") else 400
        return flask.make_response(jsonify({"error": err_msg}), status_code)
    return flask.jsonify(res.data or {"held": 0})


@voices_bp.route("/api/voices/clips", methods=["POST"])
def api_voice_card_clips() -> flask.Response:
    """Sample the exact membership shown on the card, even during backfill."""
    _, auth_error = require_admin("listen to speaker clips")
    if auth_error is not None:
        return auth_error
    payload = request.get_json(silent=True)
    ids = payload.get("voiceprint_ids") if isinstance(payload, dict) else None
    if (
        not isinstance(ids, list)
        or not ids
        or any(type(i) is not int or not 0 < i < 2**63 for i in ids)
    ):
        return flask.make_response(jsonify({"error": "Invalid voiceprint_ids."}), 400)
    return _voiceprint_clips(set(ids))


@voices_bp.route("/api/voices/voiceprints/<int:voiceprint_id>/clips", methods=["GET"])
def api_voiceprint_clips(voiceprint_id: int) -> flask.Response:
    """Playable clips for one appearance, so catalogue matches can be checked by ear."""
    _, auth_error = require_admin("listen to speaker clips")
    if auth_error is not None:
        return auth_error

    return _voiceprint_clips({voiceprint_id}, voiceprint_id=voiceprint_id)


def _voiceprint_clips(ids: set[int], **metadata: int) -> flask.Response:
    rows = [
        (vp, post, feed)
        for batch in _chunked_ints(ids)
        for vp, post, feed in (
            db.session.query(SpeakerVoiceprint, Post, Feed)
            .join(Post, SpeakerVoiceprint.post_id == Post.id)
            .join(Feed, Post.feed_id == Feed.id)
            .options(
                defer(Post.transcript_word_timestamps), load_only(Feed.id, Feed.title)
            )
            .filter(SpeakerVoiceprint.id.in_(batch))
            .all()
        )
    ]
    if len(rows) != len(ids):
        return flask.make_response(jsonify({"error": "Voiceprint not found."}), 404)
    clips = _clips_for_group_appearances(
        rows,
        _transcript_end_by_post({int(post.id) for _, post, _ in rows}),
        {},
        max_clips=3,
        audio_processor=AudioProcessor(
            config=runtime_config, logger=logger, db_session=db.session
        ),
    )
    return flask.jsonify({**metadata, "clips": clips})


@voices_bp.route("/api/voices/guess-name", methods=["POST"])
def api_voices_guess_name() -> flask.Response:
    """Ask the chat model who a voice is, from its episodes' transcripts. Writes nothing."""
    _, auth_error = require_admin("guess speaker names")
    if auth_error is not None:
        return auth_error

    payload = request.get_json(silent=True) or {}
    vp_ids = payload.get("voiceprint_ids")
    if (
        not isinstance(vp_ids, list)
        or not vp_ids
        or not all(isinstance(v, int) and not isinstance(v, bool) for v in vp_ids)
    ):
        return flask.make_response(
            jsonify({"error": "voiceprint_ids must be a non-empty list of ids."}), 400
        )
    if not getattr(runtime_config, "llm_api_key", None):
        return flask.make_response(
            jsonify({"error": "No LLM API key is configured. Add one in Settings."}),
            400,
        )

    try:
        guess = guess_speaker_name(
            vp_ids,
            lambda system, user: complete_chat(
                system, user, runtime_config, max_tokens=GUESS_MAX_TOKENS
            ),
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("Speaker name guess failed for voiceprints %s: %s", vp_ids, exc)
        return flask.make_response(jsonify({"error": "Model call failed."}), 502)
    if guess is None:
        return flask.make_response(
            jsonify({"error": "No transcript is available for this voice."}), 404
        )
    return flask.jsonify(
        {
            "name": guess.name,
            "confidence": guess.confidence,
            "evidence": guess.evidence,
            "identity_id": guess.identity_id,
            "agreeing": guess.agreeing,
            "votes": [
                {
                    "episode": vote.episode,
                    "name": vote.name,
                    "confidence": vote.confidence,
                    "evidence": vote.evidence,
                }
                for vote in guess.votes
            ],
        }
    )


@voices_bp.route("/api/voices/match", methods=["POST"])
def api_voices_match() -> flask.Response:
    """Re-run voiceprint matching on demand."""
    _, auth_error = require_admin("run voiceprint matching")
    if auth_error is not None:
        return auth_error

    payload = request.get_json(silent=True) or {}
    rematch_all = bool(payload.get("all", False))
    summary = run_matching_all(rematch_all=rematch_all, logger=logger)
    return flask.jsonify(summary)


@voices_bp.route("/api/voices/backfill", methods=["POST"])
def api_voices_backfill() -> flask.Response:
    """Start one cross-process background backfill."""
    _, auth_error = require_admin("backfill speaker voiceprints")
    if auth_error is not None:
        return auth_error
    from podcast_processor.voiceprint_backfill import acquire_lock, run_backfill

    # The thread outlives this request, so hand it the real app object, not the
    # request-bound current_app proxy.
    app = cast(Any, flask.current_app)._get_current_object()
    lock = acquire_lock(app)
    if lock is None:
        return flask.make_response(
            flask.jsonify({"error": "Voiceprint backfill already running"}), 409
        )
    thread = threading.Thread(
        target=run_backfill, args=(app, lock), daemon=True, name="voiceprint-backfill"
    )
    try:
        thread.start()
    except Exception:
        lock.close()
        raise
    return flask.make_response(flask.jsonify({"started": True}), 202)


@voices_bp.route("/api/voices/backfill", methods=["GET"])
def api_voices_backfill_status() -> flask.Response:
    _, auth_error = require_admin("view voiceprint backfill")
    if auth_error is not None:
        return auth_error
    from podcast_processor.voiceprint_backfill import read_status

    status = read_status(flask.current_app)
    status["unmatched"] = _unmatched_episodes(status.get("skipped_posts") or [])
    return flask.jsonify(status)


def _unmatched_episodes(skipped: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Episodes the last backfill skipped that still have no voiceprints."""
    reasons = {
        int(item["post_id"]): str(item.get("reason") or "")
        for item in skipped
        if isinstance(item, dict) and isinstance(item.get("post_id"), int)
    }
    if not reasons:
        return []
    with_voices = {
        int(post_id)
        for (post_id,) in db.session.query(SpeakerVoiceprint.post_id)
        .filter(SpeakerVoiceprint.post_id.in_(list(reasons)))
        .distinct()
    }
    rows = (
        db.session.query(Post.id, Post.guid, Post.title, Feed.id, Feed.title)
        .join(Feed, Post.feed_id == Feed.id)
        .filter(Post.id.in_([i for i in reasons if i not in with_voices]))
        .order_by(Post.release_date.desc(), Post.id.desc())
        .all()
    )
    return [
        {
            "post_id": int(post_id),
            "post_guid": guid,
            "title": title,
            "feed_id": int(feed_id),
            "feed_title": feed_title,
            "reason": reasons[int(post_id)],
        }
        for post_id, guid, title, feed_id, feed_title in rows
    ]


@voices_bp.route("/api/voices/identities/<int:identity_id>", methods=["PATCH"])
def api_voices_rename_identity(identity_id: int) -> flask.Response:
    """Rename an existing speaker identity."""
    _, auth_error = require_admin("rename speaker identities")
    if auth_error is not None:
        return auth_error

    payload = request.get_json(silent=True) or {}
    new_name = payload.get("name")
    if not isinstance(new_name, str) or not new_name.strip():
        return flask.make_response(
            jsonify({"error": "name must be a non-empty string."}), 400
        )

    res = writer_client.action(
        "rename_speaker_identity",
        {"identity_id": identity_id, "new_name": new_name.strip()},
        wait=True,
    )
    if not res or not res.success:
        err_msg = getattr(res, "error", "Failed to rename identity.")
        status_code = 404 if "not found" in str(err_msg).lower() else 400
        return flask.make_response(jsonify({"error": err_msg}), status_code)
    return flask.jsonify(res.data or {})


@voices_bp.route("/api/voices/identities/merge", methods=["POST"])
def api_voices_merge_identities() -> flask.Response:
    """Merge source identity into target identity and re-run matching."""
    _, auth_error = require_admin("merge speaker identities")
    if auth_error is not None:
        return auth_error

    payload = request.get_json(silent=True) or {}
    source_id = payload.get("source_identity_id")
    target_id = payload.get("target_identity_id")
    if source_id is None or target_id is None:
        return flask.make_response(
            jsonify(
                {"error": "source_identity_id and target_identity_id are required."}
            ),
            400,
        )

    allow_ids, err = _parse_allow_same_post_ids(payload)
    if err is not None:
        return err
    if type(source_id) is int and type(target_id) is int and source_id != target_id:
        source_rows = {
            int(vp_id): (int(post_id), str(label).strip())
            for vp_id, post_id, label in db.session.query(
                SpeakerVoiceprint.id,
                SpeakerVoiceprint.post_id,
                SpeakerVoiceprint.speaker_label,
            ).filter(
                SpeakerVoiceprint.identity_id == source_id,
                SpeakerVoiceprint.match_status.in_(_CONFLICT_STATUSES),
            )
        }
        conflicts = _same_post_conflict_ids(target_id, source_rows, set(allow_ids))
        if conflicts:
            return _conflict_response(conflicts, set(source_rows))

    res = writer_client.action(
        "merge_speaker_identities",
        {
            "source_identity_id": int(source_id),
            "target_identity_id": int(target_id),
            "allow_same_post_ids": allow_ids,
        },
        wait=True,
    )
    if not res or not res.success:
        err_msg = str(getattr(res, "error", None) or "Failed to merge identities.")
        mapped = _writer_conflict_response(err_msg, set())
        if mapped is not None:
            return mapped
        status_code = 404 if "not found" in str(err_msg).lower() else 400
        return flask.make_response(jsonify({"error": err_msg}), status_code)

    match_summary = run_matching_all(rematch_all=False, logger=logger)
    return flask.jsonify({**(res.data or {}), "match_summary": match_summary})
