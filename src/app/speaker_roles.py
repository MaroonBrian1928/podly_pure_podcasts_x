"""Coarse roles of an episode's voices, from the show's earlier episodes.

A role is a hint for the ad prompt: ``regular`` for a recognised person heard on
most episodes, ``ad-voice`` for a voice heard almost only in ads. Mirrored in
rust/src/speaker_history/roles.rs; outputs must match exactly.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from typing import Any

from sqlalchemy import and_, func, or_

from app.extensions import db
from app.models import (
    Feed,
    Identification,
    Post,
    SpeakerVoiceprint,
    TranscriptSegment,
)
from app.speaker_anomalies import median
from app.speaker_history import (
    Interval,
    _named_labels,
    _sidecar_db_path,
    merge_intervals,
    total_length,
)
from shared.rust_sidecar import env_flag_enabled, try_speakers

LOGGER = logging.getLogger("global_logger")

REGULARS_PROMPT_ENV = "PODLY_SPEAKER_REGULARS_PROMPT_ENABLED"
AD_VOICES_PROMPT_ENV = "PODLY_SPEAKER_AD_VOICES_PROMPT_ENABLED"

ROLE_REGULAR = "regular"
ROLE_AD_VOICE = "ad-voice"


@dataclass(frozen=True)
class RoleLimits:
    """Role thresholds; sent to the Rust op so both sides use these values."""

    max_history_episodes: int = 20
    regular_min_history_episodes: int = 5
    regular_min_episode_seconds: float = 60.0
    regular_min_episode_fraction: float = 0.60
    # Low, because a host of a three-host show with guests may speak under 10%.
    regular_min_median_share: float = 0.05
    ad_voice_min_episodes: int = 2
    ad_voice_min_ad_share: float = 0.90
    ad_voice_min_similarity: float = 0.80
    ad_voice_min_label_seconds: float = 10.0
    content_voice_max_ad_share: float = 0.50


LIMITS = RoleLimits()


@dataclass
class _Speech:
    intervals: list[Interval] = field(default_factory=list)
    ad_intervals: list[Interval] = field(default_factory=list)

    def add(self, other: _Speech) -> None:
        self.intervals.extend(other.intervals)
        self.ad_intervals.extend(other.ad_intervals)

    def seconds(self) -> tuple[float, float]:
        """Speech and ad seconds, counting overlapping segments once."""
        return (
            total_length(merge_intervals(self.intervals)),
            total_length(merge_intervals(self.ad_intervals)),
        )


# post_id -> label -> speech
_PostSpeech = dict[int, dict[str, _Speech]]


def _release_key(column: Any) -> Any:
    # Stored dates vary in format; SQLite normalises them for comparison.
    return func.strftime("%Y-%m-%d %H:%M:%f", column)


def _history_post_ids(post_id: int, feed_id: int) -> list[int]:
    """Latest earlier episodes of the feed that have voiceprints, newest first."""
    current = (
        db.session.query(_release_key(Post.release_date))
        .filter(Post.id == post_id)
        .scalar()
    )
    if current is None:
        return []
    released = _release_key(Post.release_date)
    rows = (
        db.session.query(Post.id)
        .filter(
            Post.feed_id == feed_id,
            or_(released < current, and_(released == current, Post.id < post_id)),
            db.session.query(SpeakerVoiceprint.id)
            .filter(SpeakerVoiceprint.post_id == Post.id)
            .exists(),
        )
        .order_by(released.desc(), Post.id.desc())
        .limit(LIMITS.max_history_episodes)
        .all()
    )
    return [int(row[0]) for row in rows]


def _post_speech(post_ids: list[int]) -> _PostSpeech:
    is_ad = (
        db.session.query(Identification.id)
        .filter(
            Identification.transcript_segment_id == TranscriptSegment.id,
            Identification.label == "ad",
        )
        .exists()
    )
    rows = (
        db.session.query(
            TranscriptSegment.post_id,
            TranscriptSegment.speaker_label,
            TranscriptSegment.start_time,
            TranscriptSegment.end_time,
            is_ad,
        )
        .filter(
            TranscriptSegment.post_id.in_(post_ids),
            TranscriptSegment.speaker_label.isnot(None),
        )
        .all()
    )
    speech: _PostSpeech = {post_id: {} for post_id in post_ids}
    for post_id, raw_label, start, end, ad in rows:
        label = raw_label.strip() if isinstance(raw_label, str) else ""
        if not label or start is None or end is None:
            continue
        entry = speech[int(post_id)].setdefault(label, _Speech())
        interval = (float(start), float(end))
        entry.intervals.append(interval)
        if ad:
            entry.ad_intervals.append(interval)
    return speech


def _combined(parts: Iterable[_Speech]) -> _Speech:
    combined = _Speech()
    for part in parts:
        combined.add(part)
    return combined


def _identity_role(
    identity_id: int,
    history: list[int],
    named: dict[int, dict[str, tuple[int, str]]],
    speech: _PostSpeech,
) -> str | None:
    shares: list[float] = []
    long_episodes = 0
    pooled_total = pooled_ad = 0.0
    for post_id in history:
        labels = speech[post_id]
        total, ad = _combined(
            labels[label]
            for label, (ident, _) in named.get(post_id, {}).items()
            if ident == identity_id and label in labels
        ).seconds()
        if total <= 0.0:
            continue
        episode_total, _ = _combined(labels.values()).seconds()
        shares.append(total / episode_total)
        pooled_total += total
        pooled_ad += ad
        if total >= LIMITS.regular_min_episode_seconds:
            long_episodes += 1
    if not shares:
        return None
    if pooled_ad / pooled_total >= LIMITS.ad_voice_min_ad_share:
        return ROLE_AD_VOICE if len(shares) >= LIMITS.ad_voice_min_episodes else None
    if (
        len(history) >= LIMITS.regular_min_history_episodes
        and long_episodes / len(history) >= LIMITS.regular_min_episode_fraction
        and median(shares) >= LIMITS.regular_min_median_share
    ):
        return ROLE_REGULAR
    return None


@dataclass(frozen=True)
class _Voiceprint:
    post_id: int
    label: str
    space: str
    vector: tuple[float, ...]


def _voiceprints(post_ids: list[int]) -> list[_Voiceprint]:
    from podcast_processor.voiceprints import _voiceprint_row_to_vector

    rows = (
        db.session.query(
            SpeakerVoiceprint.post_id,
            SpeakerVoiceprint.speaker_label,
            SpeakerVoiceprint.space,
            SpeakerVoiceprint.dim,
            SpeakerVoiceprint.embedding,
        )
        .filter(SpeakerVoiceprint.post_id.in_(post_ids))
        .all()
    )
    found = []
    for row in rows:
        vector = _voiceprint_row_to_vector(row)
        if vector is not None:
            found.append(
                _Voiceprint(
                    int(row.post_id), row.speaker_label.strip(), row.space, vector
                )
            )
    return found


def _heard_in_ads(speech: _PostSpeech) -> dict[tuple[int, str], bool]:
    """(post_id, label) -> True for an ad voice, False for a content voice.

    Labels that are neither are left out.
    """
    heard: dict[tuple[int, str], bool] = {}
    for post_id, labels in speech.items():
        for label, entry in labels.items():
            total, ad = entry.seconds()
            if total <= 0.0:
                continue
            share = ad / total
            if share < LIMITS.content_voice_max_ad_share:
                heard[(post_id, label)] = False
            elif (
                share >= LIMITS.ad_voice_min_ad_share
                and total >= LIMITS.ad_voice_min_label_seconds
            ):
                heard[(post_id, label)] = True
    return heard


def _voices_like_past_ads(
    post_id: int, history: list[int], speech: _PostSpeech
) -> set[str]:
    """Labels of the episode that sound like ad voices of earlier episodes."""
    from podcast_processor.voiceprints import cosine_similarity

    heard = _heard_in_ads(speech)
    ad_posts = {past_id for (past_id, _), in_ads in heard.items() if in_ads}
    if len(ad_posts) < LIMITS.ad_voice_min_episodes:
        return set()

    voiceprints = _voiceprints([post_id, *history])
    past = [v for v in voiceprints if (v.post_id, v.label) in heard]
    matched: set[str] = set()
    conflicting: set[str] = set()
    for voice in voiceprints:
        if voice.post_id != post_id:
            continue
        ad_episodes: set[int] = set()
        for other in past:
            if (
                other.space != voice.space
                or len(other.vector) != len(voice.vector)
                or cosine_similarity(voice.vector, other.vector)
                < LIMITS.ad_voice_min_similarity
            ):
                continue
            if heard[(other.post_id, other.label)]:
                ad_episodes.add(other.post_id)
            else:
                conflicting.add(voice.label)
        if len(ad_episodes) >= LIMITS.ad_voice_min_episodes:
            matched.add(voice.label)
    return matched - conflicting


def compute_speaker_roles(post_id: int) -> dict[str, str]:
    """Speaker label -> role, for the labels of the episode that have one."""
    feed_id = db.session.query(Post.feed_id).filter(Post.id == post_id).scalar()
    if feed_id is None:
        return {}
    history = _history_post_ids(post_id, int(feed_id))
    if not history:
        return {}
    named = _named_labels([int(feed_id)], post_ids=[post_id, *history])
    speech = _post_speech(history)
    roles: dict[str, str] = {}
    for label, (identity_id, _) in named.get(post_id, {}).items():
        role = _identity_role(identity_id, history, named, speech)
        if role is not None:
            roles[label] = role
    for label in _voices_like_past_ads(post_id, history, speech):
        roles.setdefault(label, ROLE_AD_VOICE)
    return roles


def _voiceprints_enabled_for(post_id: int) -> bool:
    from podcast_processor.voiceprint_backfill import _voiceprints_default
    from podcast_processor.voiceprints import feed_voiceprints_enabled

    feed = (
        db.session.query(Feed)
        .join(Post, Post.feed_id == Feed.id)
        .filter(Post.id == post_id)
        .one_or_none()
    )
    return feed is not None and feed_voiceprints_enabled(feed, _voiceprints_default())


def _roles_from_rust(post_id: int) -> dict[str, str] | None:
    result = try_speakers(
        "roles",
        {"post_id": post_id, **asdict(LIMITS)},
        db_path=_sidecar_db_path(),
    )
    if isinstance(result, dict) and all(
        role in (ROLE_REGULAR, ROLE_AD_VOICE) for role in result.values()
    ):
        return result
    return None


def speaker_roles_for_prompt(post_id: int) -> dict[str, str]:
    """Roles the enabled flags allow in the ad prompt; empty on any error."""
    try:
        wanted = {
            role
            for role, env in (
                (ROLE_REGULAR, REGULARS_PROMPT_ENV),
                (ROLE_AD_VOICE, AD_VOICES_PROMPT_ENV),
            )
            if env_flag_enabled(env)
        }
        if not wanted or not _voiceprints_enabled_for(post_id):
            return {}
        roles = _roles_from_rust(post_id)
        if roles is None:
            roles = compute_speaker_roles(post_id)
        return {label: role for label, role in roles.items() if role in wanted}
    except Exception:
        LOGGER.exception("Failed to work out speaker roles for post %s", post_id)
        return {}
