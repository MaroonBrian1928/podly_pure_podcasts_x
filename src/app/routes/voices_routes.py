"""Admin API endpoints for the Voices speaker cataloguing and review UI."""

from __future__ import annotations

import json
import logging
import threading
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote

import flask
from flask import Blueprint, jsonify, request
from sqlalchemy import func
from sqlalchemy.orm import defer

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


def _unknown_cluster_nodes(
    rows: Sequence[tuple[SpeakerVoiceprint, Post, Feed, SpeakerIdentity | None]],
) -> list[UnknownClusterNode]:
    nodes: list[UnknownClusterNode] = []
    for vp, _post, _feed, _identity in rows:
        if vp.match_status not in (None, "unknown"):
            continue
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
    rows: Sequence[tuple[SpeakerVoiceprint, Post, Feed, SpeakerIdentity | None]],
    threshold: float,
) -> list[UnknownVoiceGroup]:
    """Group unknown voiceprints, in the Rust sidecar when available."""
    unknown = [
        (int(vp.id), vp.created_at)
        for vp, _post, _feed, _identity in rows
        if vp.match_status in (None, "unknown")
    ]
    cache_key = (float(threshold), tuple(sorted(unknown, key=lambda item: item[0])))
    with _unknown_group_cache_lock:
        cached = _unknown_group_cache.get(cache_key)
    if cached is not None:
        return cached

    nodes = _unknown_cluster_nodes(rows)
    groups = _rust_group_unknown(threshold)
    # The sidecar reads the database separately; if a backfill changed the
    # unknown set since `rows` were loaded, its groups could hold voiceprints
    # this response never shows, so group the loaded rows instead.
    loaded_ids = {node.voiceprint_id for node in nodes}
    if (
        groups is None
        or {vp_id for group in groups for vp_id in group.voiceprint_ids} != loaded_ids
    ):
        groups = group_unknown_voiceprints(nodes, threshold=threshold)
    with _unknown_group_cache_lock:
        if len(_unknown_group_cache) >= _UNKNOWN_GROUP_CACHE_SIZE:
            _unknown_group_cache.pop(next(iter(_unknown_group_cache)))
        _unknown_group_cache[cache_key] = groups
    return groups


def _rust_group_unknown(threshold: float) -> list[UnknownVoiceGroup] | None:
    from shared.rust_sidecar import try_group_unknown_voiceprints

    database = db.engine.url.database
    if not database or database == ":memory:":
        return None
    payload = try_group_unknown_voiceprints(db_path=Path(database), threshold=threshold)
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


def _load_voiceprint_rows() -> list[
    tuple[SpeakerVoiceprint, Post, Feed, SpeakerIdentity | None]
]:
    rows = (
        db.session.query(SpeakerVoiceprint, Post, Feed, SpeakerIdentity)
        .join(Post, SpeakerVoiceprint.post_id == Post.id)
        .join(Feed, Post.feed_id == Feed.id)
        .outerjoin(SpeakerIdentity, SpeakerVoiceprint.identity_id == SpeakerIdentity.id)
        .options(defer(Post.transcript_word_timestamps))
        .order_by(
            Post.release_date.desc(),
            SpeakerVoiceprint.post_id.desc(),
            SpeakerVoiceprint.id.asc(),
        )
        .all()
    )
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

    rows = _load_voiceprint_rows()
    all_identities = (
        db.session.query(SpeakerIdentity).order_by(SpeakerIdentity.name.asc()).all()
    )
    post_ids = {int(post.id) for _, post, _, _ in rows}
    talk_seconds_map = _talk_seconds_by_post_label(post_ids)

    appearances_by_identity: dict[int, list[dict[str, Any]]] = defaultdict(list)
    feed_stats: dict[int, dict[str, Any]] = {}
    review_count = 0
    unknown_vp_count = 0
    appearance_ids = _appearance_voiceprint_ids(rows)

    for vp, post, feed, identity in rows:
        if vp.match_status == "review":
            review_count += 1
        elif vp.match_status in (None, "unknown"):
            unknown_vp_count += 1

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

    unknown_groups = _group_unknown(rows, default_unknown_group_threshold())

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

    return flask.jsonify(
        {
            "identities": identities_payload,
            "feeds": feeds_payload,
            "summary": {
                "identity_count": len(all_identities),
                "review_count": review_count,
                "unknown_group_count": len(unknown_groups),
                "unknown_voiceprint_count": unknown_vp_count,
            },
        }
    )


@voices_bp.route("/api/voices/review-queue", methods=["GET"])
def api_voices_review_queue() -> flask.Response:
    """Return 'review' cards and similarity-grouped 'unknown' cards with playable clips."""
    _, auth_error = require_admin("review speaker voices")
    if auth_error is not None:
        return auth_error

    threshold, err = _parse_threshold_arg()
    if err is not None:
        return err

    rows = _load_voiceprint_rows()
    by_vp_id = {
        int(vp.id): (vp, post, feed, identity) for vp, post, feed, identity in rows
    }

    review_rows = [
        (vp, post, feed, identity)
        for vp, post, feed, identity in rows
        if vp.match_status == "review"
    ]
    unknown_groups = _group_unknown(rows, threshold)

    needed_post_ids: set[int] = {int(post.id) for _, post, _, _ in review_rows}
    for group in unknown_groups:
        needed_post_ids.update(group.post_ids)

    talk_seconds_map = _talk_seconds_by_post_label(needed_post_ids)
    transcript_ends_by_post = _transcript_end_by_post(needed_post_ids)
    removed_windows_cache: dict[int, list[tuple[float, float]]] = {}
    audio_processor = AudioProcessor(
        config=runtime_config,
        logger=logger,
        db_session=db.session,
    )

    review_cards: list[dict[str, Any]] = []
    for vp, post, feed, identity in review_rows:
        appearance = _serialize_appearance(vp, post, feed, talk_seconds_map)
        clips = _clips_for_group_appearances(
            [(vp, post, feed)],
            transcript_ends_by_post,
            removed_windows_cache,
            max_clips=3,
            audio_processor=audio_processor,
        )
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
                "clips": clips,
            }
        )

    unknown_cards: list[dict[str, Any]] = []
    for group in unknown_groups:
        group_tuples: list[tuple[SpeakerVoiceprint, Post, Feed]] = []
        appearances: list[dict[str, Any]] = []
        feed_ids: set[int] = set()
        for vp_id in group.voiceprint_ids:
            entry = by_vp_id.get(vp_id)
            if entry is None:
                continue
            vp, post, feed, _ = entry
            group_tuples.append((vp, post, feed))
            appearances.append(_serialize_appearance(vp, post, feed, talk_seconds_map))
            feed_ids.add(int(feed.id))

        clips = _clips_for_group_appearances(
            group_tuples,
            transcript_ends_by_post,
            removed_windows_cache,
            max_clips=3,
            audio_processor=audio_processor,
        )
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
                "clips": clips,
            }
        )

    identities = [
        {"id": int(item.id), "name": item.name}
        for item in db.session.query(SpeakerIdentity)
        .order_by(SpeakerIdentity.name.asc())
        .all()
    ]

    return flask.jsonify(
        {
            "review_cards": review_cards,
            "unknown_groups": unknown_cards,
            "identities": identities,
            "threshold": threshold,
        }
    )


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
    if not isinstance(name, str) or not name.strip():
        return flask.make_response(
            jsonify({"error": "name must be a non-empty string."}), 400
        )

    res = writer_client.action(
        "assign_voiceprints_identity",
        {"voiceprint_ids": vp_ids, "identity_name": name.strip()},
        wait=True,
    )
    if not res or not res.success:
        return flask.make_response(
            jsonify({"error": getattr(res, "error", "Failed to assign identity.")}),
            400,
        )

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


@voices_bp.route("/api/voices/voiceprints/<int:voiceprint_id>/clips", methods=["GET"])
def api_voiceprint_clips(voiceprint_id: int) -> flask.Response:
    """Playable clips for one appearance, so catalogue matches can be checked by ear."""
    _, auth_error = require_admin("listen to speaker clips")
    if auth_error is not None:
        return auth_error

    row = (
        db.session.query(SpeakerVoiceprint, Post, Feed)
        .join(Post, SpeakerVoiceprint.post_id == Post.id)
        .join(Feed, Post.feed_id == Feed.id)
        .filter(SpeakerVoiceprint.id == voiceprint_id)
        .first()
    )
    if row is None:
        return flask.make_response(jsonify({"error": "Voiceprint not found."}), 404)
    vp, post, feed = row
    clips = _clips_for_group_appearances(
        [(vp, post, feed)],
        _transcript_end_by_post({int(post.id)}),
        {},
        max_clips=3,
        audio_processor=AudioProcessor(
            config=runtime_config, logger=logger, db_session=db.session
        ),
    )
    return flask.jsonify({"voiceprint_id": int(vp.id), "clips": clips})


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
        return flask.make_response(
            jsonify({"error": "The model call failed. Please try again."}), 502
        )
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

    return flask.jsonify(read_status(flask.current_app))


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

    res = writer_client.action(
        "merge_speaker_identities",
        {
            "source_identity_id": int(source_id),
            "target_identity_id": int(target_id),
        },
        wait=True,
    )
    if not res or not res.success:
        err_msg = getattr(res, "error", "Failed to merge identities.")
        status_code = 404 if "not found" in str(err_msg).lower() else 400
        return flask.make_response(jsonify({"error": err_msg}), status_code)

    match_summary = run_matching_all(rematch_all=False, logger=logger)
    return flask.jsonify({**(res.data or {}), "match_summary": match_summary})
