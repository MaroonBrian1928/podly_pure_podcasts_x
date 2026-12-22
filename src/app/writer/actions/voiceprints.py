"""Writer actions for speaker identities and voiceprints."""

from __future__ import annotations

import base64
import binascii
import json
import math
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from app.extensions import db
from app.models import (
    Feed,
    Post,
    SpeakerIdentity,
    SpeakerVoiceprint,
    SpeakerVoiceprintRejection,
    TranscriptSegment,
)

_VALID_BACKFILL_STATUSES = frozenset({"verified", "auto", "review"})
_VALID_MATCH_STATUSES = frozenset({"auto", "verified", "review", "unknown"})
# Statuses that count as "this label is this person" for the same-post rule.
_CONFLICT_STATUSES = ("verified", "auto")
HELD_STATUS = "held"


def _parse_allow_same_post_ids(raw: Any) -> set[int]:
    if raw is None:
        return set()
    if not isinstance(raw, list):
        raise ValueError("allow_same_post_ids must be a list of integers")
    allowed: set[int] = set()
    for item in raw:
        if item is None or isinstance(item, bool):
            raise ValueError("allow_same_post_ids must be a list of integers")
        allowed.add(int(item))
    return allowed


def _raise_on_same_post_conflicts(
    identity_id: int, post_ids: Any, allow_same_post_ids: set[int]
) -> None:
    """Refuse a write that leaves one person with two labels in an episode."""
    conflicts: list[dict[str, Any]] = []
    for post_id in sorted(set(post_ids) - allow_same_post_ids):
        labels = {
            str(label).strip()
            for (label,) in db.session.query(SpeakerVoiceprint.speaker_label).filter(
                SpeakerVoiceprint.post_id == post_id,
                SpeakerVoiceprint.identity_id == identity_id,
                SpeakerVoiceprint.match_status.in_(_CONFLICT_STATUSES),
            )
        }
        if len(labels) >= 2:
            conflicts.append({"post_id": post_id, "speaker_labels": sorted(labels)})
    if conflicts:
        encoded = json.dumps(conflicts, separators=(",", ":"), ensure_ascii=False)
        raise ValueError(f"same_post_conflict:{encoded}")


def _would_conflict(post_id: int, identity_id: int, label: str) -> bool:
    """True when another label of this post already holds the identity."""
    others = db.session.query(SpeakerVoiceprint.speaker_label).filter(
        SpeakerVoiceprint.post_id == post_id,
        SpeakerVoiceprint.identity_id == identity_id,
        SpeakerVoiceprint.match_status.in_(_CONFLICT_STATUSES),
    )
    return any(str(other).strip() != label.strip() for (other,) in others)


def _utc_now_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _decode_embedding_bytes(raw_b64: Any, dim: int) -> bytes:
    if not isinstance(raw_b64, str) or not raw_b64:
        raise ValueError("embedding_b64 must be a non-empty base64 string")
    if dim <= 0:
        raise ValueError("dim must be a positive integer")
    try:
        blob = base64.b64decode(raw_b64.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
        raise ValueError(f"invalid embedding_b64: {exc}") from exc
    expected_len = dim * 4
    if len(blob) != expected_len:
        raise ValueError(
            f"embedding byte length {len(blob)} does not match dim {dim} ({expected_len} bytes)"
        )
    return blob


def _optional_finite_float(value: Any, field_name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite number or null")
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError(f"{field_name} must be finite")
    return parsed


def _get_or_create_identity(name: str) -> SpeakerIdentity:
    cleaned = name.strip()
    if not cleaned:
        raise ValueError("identity_name must be a non-empty string")
    existing = (
        db.session.query(SpeakerIdentity)
        .filter(SpeakerIdentity.name == cleaned)
        .first()
    )
    if existing is not None:
        return existing
    identity = SpeakerIdentity(name=cleaned, created_at=_utc_now_naive())
    db.session.add(identity)
    db.session.flush()
    return identity


def replace_server_voiceprints_action(params: dict[str, Any]) -> dict[str, Any]:
    post_id = params.get("post_id")
    model = params.get("model")
    space = params.get("space")
    voiceprints = params.get("voiceprints")

    if post_id is None or isinstance(post_id, bool):
        raise ValueError("post_id is required")
    post_id_i = int(post_id)

    if not isinstance(model, str) or not model.strip():
        raise ValueError("model must be a non-empty string")
    if not isinstance(space, str) or not space.strip():
        raise ValueError("space must be a non-empty string")
    if not isinstance(voiceprints, list):
        raise ValueError("voiceprints must be a list")

    post = db.session.get(Post, post_id_i)
    if post is None:
        raise ValueError(f"Post {post_id_i} not found")

    model_s = model.strip()
    space_s = space.strip()

    db.session.query(SpeakerVoiceprintRejection).filter(
        SpeakerVoiceprintRejection.voiceprint_id.in_(
            db.session.query(SpeakerVoiceprint.id).filter(
                SpeakerVoiceprint.post_id == post_id_i,
                SpeakerVoiceprint.source == "server",
            )
        )
    ).delete(synchronize_session=False)
    db.session.query(SpeakerVoiceprint).filter(
        SpeakerVoiceprint.post_id == post_id_i,
        SpeakerVoiceprint.source == "server",
    ).delete(synchronize_session=False)

    now = _utc_now_naive()
    replaced = 0
    for item in voiceprints:
        if not isinstance(item, dict):
            raise ValueError("each voiceprint must be an object")
        raw_label = item.get("speaker_label")
        if not isinstance(raw_label, str) or not raw_label.strip():
            raise ValueError("speaker_label must be a non-empty string")
        label = raw_label.strip()
        raw_dim = item.get("dim")
        if raw_dim is None or isinstance(raw_dim, bool):
            raise ValueError("dim must be a positive integer")
        dim_i = int(raw_dim)
        blob = _decode_embedding_bytes(item.get("embedding_b64"), dim_i)
        clean_seconds = _optional_finite_float(
            item.get("clean_seconds"), "clean_seconds"
        )

        existing = (
            db.session.query(SpeakerVoiceprint)
            .filter_by(post_id=post_id_i, speaker_label=label, model=model_s)
            .first()
        )
        if existing is not None:
            existing.space = space_s
            existing.dim = dim_i
            existing.embedding = blob
            existing.clean_seconds = clean_seconds
            existing.source = "server"
            existing.identity_id = None
            existing.match_score = None
            existing.match_status = None
            existing.created_at = now
        else:
            db.session.add(
                SpeakerVoiceprint(
                    post_id=post_id_i,
                    speaker_label=label,
                    model=model_s,
                    space=space_s,
                    dim=dim_i,
                    embedding=blob,
                    clean_seconds=clean_seconds,
                    source="server",
                    identity_id=None,
                    match_score=None,
                    match_status=None,
                    created_at=now,
                )
            )
        replaced += 1

    db.session.flush()
    return {"post_id": post_id_i, "replaced": replaced}


def _resolve_backfill_identity(item: dict[str, Any]) -> tuple[int | None, str | None]:
    identity_name = item.get("identity_name")
    match_status = item.get("match_status")
    if identity_name is None:
        if match_status is not None:
            raise ValueError("match_status cannot be set without identity_name")
        return None, None
    if not isinstance(identity_name, str) or not identity_name.strip():
        raise ValueError("identity_name must be a non-empty string or null")
    identity = _get_or_create_identity(identity_name)
    if match_status is None:
        return int(identity.id), "verified"
    if (
        not isinstance(match_status, str)
        or match_status not in _VALID_BACKFILL_STATUSES
    ):
        raise ValueError(
            "match_status for named backfill must be 'verified', 'auto', or 'review'"
        )
    return int(identity.id), match_status


def _require_non_empty_field(item: dict[str, Any], key: str) -> str:
    value = item.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} must be a non-empty string")
    return value.strip()


def _upsert_single_backfill_item(item: Any, now: datetime) -> bool:
    """Write one backfill row; True when its match was downgraded to review."""
    if not isinstance(item, dict):
        raise ValueError("each backfill item must be an object")
    raw_post_id = item.get("post_id")
    if raw_post_id is None or isinstance(raw_post_id, bool):
        raise ValueError("post_id is required")
    post_id_i = int(raw_post_id)
    if db.session.get(Post, post_id_i) is None:
        raise ValueError(f"Post {post_id_i} not found")

    label = _require_non_empty_field(item, "speaker_label")
    model_s = _require_non_empty_field(item, "model")
    space_s = _require_non_empty_field(item, "space")

    raw_dim = item.get("dim")
    if raw_dim is None or isinstance(raw_dim, bool):
        raise ValueError("dim must be a positive integer")
    dim_i = int(raw_dim)
    blob = _decode_embedding_bytes(item.get("embedding_b64"), dim_i)
    clean_seconds = _optional_finite_float(item.get("clean_seconds"), "clean_seconds")
    identity_id, resolved_status = _resolve_backfill_identity(item)

    existing = (
        db.session.query(SpeakerVoiceprint)
        .filter_by(post_id=post_id_i, speaker_label=label, model=model_s)
        .first()
    )
    if existing is not None and existing.match_status == HELD_STATUS:
        existing.space = space_s
        existing.dim = dim_i
        existing.embedding = blob
        existing.clean_seconds = clean_seconds
        existing.source = "backfill"
        existing.created_at = now
        return False

    downgraded = False
    if (
        identity_id is not None
        and resolved_status in _CONFLICT_STATUSES
        and _would_conflict(post_id_i, identity_id, label)
    ):
        resolved_status = "review"
        downgraded = True

    if existing is not None:
        existing.space = space_s
        existing.dim = dim_i
        existing.embedding = blob
        existing.clean_seconds = clean_seconds
        existing.source = "backfill"
        if identity_id is not None:
            existing.identity_id = identity_id
            existing.match_score = None
            existing.match_status = resolved_status
        existing.created_at = now
    else:
        db.session.add(
            SpeakerVoiceprint(
                post_id=post_id_i,
                speaker_label=label,
                model=model_s,
                space=space_s,
                dim=dim_i,
                embedding=blob,
                clean_seconds=clean_seconds,
                source="backfill",
                identity_id=identity_id,
                match_score=None,
                match_status=resolved_status,
                created_at=now,
            )
        )
    return downgraded


def time_ms(seconds: Any) -> int:
    """Whole milliseconds, rounded half up; the Rust writer rounds identically."""
    return math.floor(float(seconds) * 1000.0 + 0.5)


def _labeled_segments_now(post_id: int) -> list[list[Any]]:
    rows = (
        db.session.query(
            TranscriptSegment.id,
            TranscriptSegment.sequence_num,
            TranscriptSegment.speaker_label,
            TranscriptSegment.start_time,
            TranscriptSegment.end_time,
        )
        .filter(
            TranscriptSegment.post_id == post_id,
            TranscriptSegment.speaker_label.isnot(None),
        )
        .all()
    )
    return sorted(
        [int(r[0]), int(r[1]), str(r[2]), time_ms(r[3]), time_ms(r[4])] for r in rows
    )


def _same_json(left: Any, right: Any) -> bool:
    """JSON equality with 1 == 1.0; mirrors `same_json` in the Rust writer."""
    if isinstance(left, bool) or isinstance(right, bool):
        return left is right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return float(left) == float(right)
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return len(left) == len(right) and all(
            map(_same_json, left, right, strict=True)
        )
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _same_json(value, right[key]) for key, value in left.items()
        )
    return bool(left == right)


def _cut_state_unchanged(post_id: int, guard: dict[str, Any]) -> bool:
    """True when the post still has the cuts backfill mapped times with."""
    expected_duration = _optional_finite_float(
        guard.get("duration"), "require_unchanged.duration"
    )
    if "removed_ad_windows" not in guard and "duration" not in guard:
        return True
    current = (
        db.session.query(Post.removed_ad_windows, Post.duration)
        .filter(Post.id == post_id)
        .first()
    )
    if current is None:
        return False
    if "removed_ad_windows" in guard and not _same_json(
        current[0], guard["removed_ad_windows"]
    ):
        return False
    return "duration" not in guard or _same_json(current[1], expected_duration)


def _backfill_guard_holds(guard: Any) -> bool:
    """True when the post still has no voiceprints and the same labelled lines.

    The in-app backfill reads the transcript, then waits for the server to be
    idle and transcribes remotely; a reprocess in between replaces the
    transcript or writes fresh voiceprints.
    """
    if guard is None:
        return True
    if not isinstance(guard, dict):
        raise ValueError("require_unchanged must be an object")
    raw_post_id = guard.get("post_id")
    if raw_post_id is None or isinstance(raw_post_id, bool):
        raise ValueError("require_unchanged.post_id is required")
    post_id = int(raw_post_id)
    expected = guard.get("segments")
    if not isinstance(expected, list):
        raise ValueError("require_unchanged.segments must be a list")
    if (
        db.session.query(SpeakerVoiceprint.id).filter_by(post_id=post_id).first()
        is not None
    ):
        return False
    if _labeled_segments_now(post_id) != [list(item) for item in expected]:
        return False
    if "feed_voiceprints_enabled" in guard:
        # The show's own setting when backfill started; switching the show on
        # or off during the remote call cancels the write.
        expected_setting = guard["feed_voiceprints_enabled"]
        if expected_setting is not None and not isinstance(expected_setting, bool):
            raise ValueError(
                "require_unchanged.feed_voiceprints_enabled must be a boolean or null"
            )
        current_setting = (
            db.session.query(Feed.voiceprints_enabled)
            .join(Post, Post.feed_id == Feed.id)
            .filter(Post.id == post_id)
            .scalar()
        )
        if current_setting != expected_setting:
            return False
    return _cut_state_unchanged(post_id, guard)


def upsert_voiceprints_backfill_action(params: dict[str, Any]) -> dict[str, Any]:
    items = params.get("items")
    if not isinstance(items, list):
        raise ValueError("items must be a list")
    if not _backfill_guard_holds(params.get("require_unchanged")):
        return {"upserted": 0, "skipped": "changed"}

    now = _utc_now_naive()
    downgraded = 0
    for item in items:
        if _upsert_single_backfill_item(item, now):
            downgraded += 1
        # Later items in the batch are checked against this one.
        db.session.flush()

    result: dict[str, Any] = {"upserted": len(items)}
    if downgraded:
        result["downgraded_conflicts"] = downgraded
    return result


def name_speaker_voiceprint_action(params: dict[str, Any]) -> dict[str, Any]:
    post_id = params.get("post_id")
    speaker_label = params.get("speaker_label")
    identity_name = params.get("identity_name")
    model = params.get("model")
    allow_same_post_ids = _parse_allow_same_post_ids(params.get("allow_same_post_ids"))

    if post_id is None or isinstance(post_id, bool):
        raise ValueError("post_id is required")
    post_id_i = int(post_id)

    if not isinstance(speaker_label, str) or not speaker_label.strip():
        raise ValueError("speaker_label must be a non-empty string")
    if not isinstance(identity_name, str) or not identity_name.strip():
        raise ValueError("identity_name must be a non-empty string")
    if model is not None and (not isinstance(model, str) or not model.strip()):
        raise ValueError("model must be a non-empty string or null")

    label = speaker_label.strip()
    name = identity_name.strip()

    query = db.session.query(SpeakerVoiceprint).filter(
        SpeakerVoiceprint.post_id == post_id_i,
        SpeakerVoiceprint.speaker_label == label,
    )
    if model is not None:
        query = query.filter(SpeakerVoiceprint.model == model.strip())

    rows = query.all()
    if not rows:
        raise ValueError(
            f"No voiceprint found for post {post_id_i} and speaker_label {label!r}"
        )

    identity = _get_or_create_identity(name)
    for row in rows:
        row.identity_id = int(identity.id)
        row.match_status = "verified"
        row.match_score = None

    db.session.flush()
    _raise_on_same_post_conflicts(int(identity.id), {post_id_i}, allow_same_post_ids)
    return {
        "identity_id": int(identity.id),
        "identity_name": name,
        "updated": len(rows),
    }


_MatchUpdate = tuple[SpeakerVoiceprint, int | None, float | None, str | None]


def _match_target_unchanged(
    item: dict[str, Any], row: SpeakerVoiceprint | None, identity_id: int | None
) -> bool:
    """True when the ids still name the rows the decision was computed from.

    SQLite reuses the ids of deleted rows, so an id alone does not prove that.
    """
    raw_post_id = item.get("expected_post_id")
    if isinstance(raw_post_id, bool):
        raise ValueError("expected_post_id must be an integer or null")
    expected_post_id = int(raw_post_id) if raw_post_id is not None else None
    expected_label = item.get("expected_speaker_label")
    if expected_label is not None and not isinstance(expected_label, str):
        raise ValueError("expected_speaker_label must be a string or null")
    expected_name = item.get("expected_identity_name")
    if expected_name is not None and not isinstance(expected_name, str):
        raise ValueError("expected_identity_name must be a string or null")

    if row is None:
        return False
    if expected_post_id is not None and row.post_id != expected_post_id:
        return False
    if expected_label is not None and row.speaker_label != expected_label:
        return False
    if identity_id is None:
        return True
    identity = db.session.get(SpeakerIdentity, identity_id)
    return identity is not None and expected_name in (None, identity.name)


def _accepted_match_updates(updates: list[Any]) -> list[_MatchUpdate]:
    """Validate match updates; drop those a verified, held or rejected row refuses."""
    accepted: list[_MatchUpdate] = []
    for item in updates:
        if not isinstance(item, dict):
            raise ValueError("each match update must be an object")
        raw_id = item.get("id")
        if raw_id is None or isinstance(raw_id, bool):
            raise ValueError("id is required")
        vp_id = int(raw_id)

        raw_identity_id = item.get("identity_id")
        if raw_identity_id is not None and isinstance(raw_identity_id, bool):
            raise ValueError("identity_id must be an integer or null")
        identity_id = int(raw_identity_id) if raw_identity_id is not None else None

        match_score = _optional_finite_float(item.get("match_score"), "match_score")
        match_status = item.get("match_status")
        if match_status is not None and (
            not isinstance(match_status, str)
            or match_status not in _VALID_MATCH_STATUSES
        ):
            raise ValueError("invalid match_status")

        row = db.session.get(SpeakerVoiceprint, vp_id)
        target_unchanged = _match_target_unchanged(item, row, identity_id)
        if (
            row is None
            or not target_unchanged
            or row.match_status in ("verified", HELD_STATUS)
        ):
            continue
        # Decisions are computed before this transaction; a rejection made
        # meanwhile must win.
        if (
            identity_id is not None
            and db.session.get(SpeakerVoiceprintRejection, (vp_id, identity_id))
            is not None
        ):
            continue
        accepted.append((row, identity_id, match_score, match_status))
    return accepted


def update_voiceprint_matches_action(params: dict[str, Any]) -> dict[str, Any]:
    updates = params.get("updates")
    if not isinstance(updates, list):
        raise ValueError("updates must be a list")

    accepted = _accepted_match_updates(updates)

    # Labels giving up an identity release it first, so the conflict check below
    # doesn't depend on the order of the updates.
    for row, identity_id, _, match_status in accepted:
        if row.match_status in _CONFLICT_STATUSES and (
            row.identity_id != identity_id or match_status not in _CONFLICT_STATUSES
        ):
            row.match_status = None
    db.session.flush()

    updated = 0
    downgraded = 0
    for row, identity_id, match_score, match_status in accepted:
        # An earlier update in this batch may have verified the row.
        if row.match_status == "verified":
            continue
        if (
            identity_id is not None
            and match_status in _CONFLICT_STATUSES
            and _would_conflict(int(row.post_id), identity_id, str(row.speaker_label))
        ):
            row.match_status = "review"
            downgraded += 1
        else:
            row.match_status = match_status

        row.identity_id = identity_id
        row.match_score = match_score
        updated += 1
        db.session.flush()

    result: dict[str, Any] = {"updated": updated}
    if downgraded:
        result["downgraded_conflicts"] = downgraded
    return result


def _parse_voiceprint_id_list(raw: Any) -> list[int]:
    if not isinstance(raw, list) or not raw:
        raise ValueError("voiceprint_ids must be a non-empty list of integers")
    ids: list[int] = []
    seen: set[int] = set()
    for item in raw:
        if item is None or isinstance(item, bool):
            raise ValueError("voiceprint_ids must contain integers")
        vp_id = int(item)
        if vp_id not in seen:
            seen.add(vp_id)
            ids.append(vp_id)
    return ids


def assign_voiceprints_identity_action(params: dict[str, Any]) -> dict[str, Any]:
    vp_ids = _parse_voiceprint_id_list(params.get("voiceprint_ids"))
    raw_name = params.get("identity_name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise ValueError("identity_name must be a non-empty string")
    name = raw_name.strip()
    allow_same_post_ids = _parse_allow_same_post_ids(params.get("allow_same_post_ids"))

    rows = (
        db.session.query(SpeakerVoiceprint)
        .filter(SpeakerVoiceprint.id.in_(vp_ids))
        .all()
    )
    found = {int(row.id) for row in rows}
    missing = [vp_id for vp_id in vp_ids if vp_id not in found]
    if missing:
        raise ValueError(f"unknown voiceprint ids: {missing}")

    identity = _get_or_create_identity(name)
    for row in rows:
        row.identity_id = int(identity.id)
        row.match_status = "verified"
        row.match_score = None

    db.session.flush()
    _raise_on_same_post_conflicts(
        int(identity.id), {int(row.post_id) for row in rows}, allow_same_post_ids
    )
    return {
        "identity_id": int(identity.id),
        "identity_name": name,
        "updated": len(rows),
    }


def reject_voiceprint_suggestion_action(params: dict[str, Any]) -> dict[str, Any]:
    vp_ids = _parse_voiceprint_id_list(params.get("voiceprint_ids"))
    rows = (
        db.session.query(SpeakerVoiceprint)
        .filter(SpeakerVoiceprint.id.in_(vp_ids))
        .all()
    )
    updated = 0
    for row in rows:
        if row.match_status == "verified":
            continue
        if row.identity_id is not None:
            key = (int(row.id), int(row.identity_id))
            if db.session.get(SpeakerVoiceprintRejection, key) is None:
                db.session.add(
                    SpeakerVoiceprintRejection(voiceprint_id=key[0], identity_id=key[1])
                )
        row.identity_id = None
        row.match_score = None
        row.match_status = "unknown"
        updated += 1

    db.session.flush()
    return {"updated": updated}


def rename_speaker_identity_action(params: dict[str, Any]) -> dict[str, Any]:
    raw_id = params.get("identity_id")
    if raw_id is None or isinstance(raw_id, bool):
        raise ValueError("identity_id is required")
    identity_id = int(raw_id)

    raw_name = params.get("new_name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise ValueError("new_name must be a non-empty string")
    new_name = raw_name.strip()

    identity = db.session.get(SpeakerIdentity, identity_id)
    if identity is None:
        raise ValueError(f"Identity {identity_id} not found")

    conflict = (
        db.session.query(SpeakerIdentity)
        .filter(SpeakerIdentity.name == new_name, SpeakerIdentity.id != identity_id)
        .first()
    )
    if conflict is not None:
        raise ValueError(f"Identity name '{new_name}' already exists")

    identity.name = new_name
    db.session.flush()
    return {"identity_id": identity_id, "name": new_name}


def merge_speaker_identities_action(params: dict[str, Any]) -> dict[str, Any]:
    raw_source = params.get("source_identity_id")
    raw_target = params.get("target_identity_id")
    if raw_source is None or isinstance(raw_source, bool):
        raise ValueError("source_identity_id is required")
    if raw_target is None or isinstance(raw_target, bool):
        raise ValueError("target_identity_id is required")

    allow_same_post_ids = _parse_allow_same_post_ids(params.get("allow_same_post_ids"))
    source_id = int(raw_source)
    target_id = int(raw_target)
    if source_id == target_id:
        raise ValueError("source_identity_id and target_identity_id must differ")

    source = db.session.get(SpeakerIdentity, source_id)
    if source is None:
        raise ValueError(f"Source identity {source_id} not found")
    target = db.session.get(SpeakerIdentity, target_id)
    if target is None:
        raise ValueError(f"Target identity {target_id} not found")

    moved_post_ids = {
        int(post_id)
        for (post_id,) in db.session.query(SpeakerVoiceprint.post_id).filter(
            SpeakerVoiceprint.identity_id == source_id
        )
    }
    reassigned = (
        db.session.query(SpeakerVoiceprint)
        .filter(SpeakerVoiceprint.identity_id == source_id)
        .update({"identity_id": target_id}, synchronize_session=False)
    )
    for rejection in (
        db.session.query(SpeakerVoiceprintRejection)
        .filter_by(identity_id=source_id)
        .all()
    ):
        if (
            db.session.get(
                SpeakerVoiceprintRejection, (rejection.voiceprint_id, target_id)
            )
            is None
        ):
            db.session.add(
                SpeakerVoiceprintRejection(
                    voiceprint_id=rejection.voiceprint_id, identity_id=target_id
                )
            )
    db.session.query(SpeakerVoiceprintRejection).filter_by(
        identity_id=source_id
    ).delete(synchronize_session=False)
    db.session.delete(source)
    db.session.flush()
    _raise_on_same_post_conflicts(target_id, moved_post_ids, allow_same_post_ids)
    return {
        "source_identity_id": source_id,
        "target_identity_id": target_id,
        "reassigned": int(reassigned),
    }


def delete_feed_voiceprints_action(params: dict[str, Any]) -> dict[str, Any]:
    """Delete every voiceprint of a show, with its rejections."""
    raw_feed_id = params.get("feed_id")
    if raw_feed_id is None or isinstance(raw_feed_id, bool):
        raise ValueError("feed_id is required")
    feed_id = int(raw_feed_id)
    feed_posts = select(Post.id).where(Post.feed_id == feed_id)
    feed_voiceprints = select(SpeakerVoiceprint.id).where(
        SpeakerVoiceprint.post_id.in_(feed_posts)
    )
    db.session.query(SpeakerVoiceprintRejection).filter(
        SpeakerVoiceprintRejection.voiceprint_id.in_(feed_voiceprints)
    ).delete(synchronize_session=False)
    deleted = (
        db.session.query(SpeakerVoiceprint)
        .filter(SpeakerVoiceprint.post_id.in_(feed_posts))
        .delete(synchronize_session=False)
    )
    db.session.flush()
    return {"deleted": int(deleted)}


def hold_voiceprints_action(params: dict[str, Any]) -> dict[str, Any]:
    """Take names off specific voiceprints and hold them for an admin to name."""
    raw_items = params.get("voiceprints")
    if not isinstance(raw_items, list):
        raise ValueError("voiceprints must be a list")
    record_rejection = params.get("record_rejection", False)
    if not isinstance(record_rejection, bool):
        raise ValueError("record_rejection must be a boolean")

    parsed: list[tuple[int, int | None]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            raise ValueError("each voiceprint must be an object")
        raw_id = item.get("id")
        if raw_id is None or isinstance(raw_id, bool):
            raise ValueError("id is required")
        raw_identity = item.get("expected_identity_id")
        if isinstance(raw_identity, bool):
            raise ValueError("expected_identity_id must be an integer or null")
        expected_status = item.get("expected_status")
        if not isinstance(expected_status, str):
            raise ValueError("expected_status must be a string")
        expected_identity = int(raw_identity) if raw_identity is not None else None
        vp_id = int(raw_id)
        row = db.session.get(SpeakerVoiceprint, vp_id)
        if row is None:
            raise ValueError(f"hold_mismatch: voiceprint {vp_id} not found")
        actual_identity = int(row.identity_id) if row.identity_id is not None else None
        if actual_identity != expected_identity or row.match_status != expected_status:
            raise ValueError(
                f"hold_mismatch: voiceprint {vp_id} expected identity "
                f"{expected_identity} status {expected_status}, found identity "
                f"{actual_identity} status {row.match_status}"
            )
        parsed.append((vp_id, expected_identity))

    for vp_id, expected_identity in parsed:
        row = db.session.get(SpeakerVoiceprint, vp_id)
        if row is None:
            continue
        if (
            record_rejection
            and expected_identity is not None
            and db.session.get(SpeakerVoiceprintRejection, (vp_id, expected_identity))
            is None
        ):
            db.session.add(
                SpeakerVoiceprintRejection(
                    voiceprint_id=vp_id, identity_id=expected_identity
                )
            )
        row.identity_id = None
        row.match_score = None
        row.match_status = HELD_STATUS

    db.session.flush()
    return {"held": len(parsed)}
