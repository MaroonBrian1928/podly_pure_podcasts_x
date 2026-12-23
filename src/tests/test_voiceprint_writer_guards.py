"""Same-post conflict guards and the hold action of the voiceprint writer."""

from __future__ import annotations

import base64
import json
import struct
from typing import Any

import pytest
from sqlalchemy import text

from app.extensions import db
from app.models import (
    Feed,
    Post,
    SpeakerIdentity,
    SpeakerVoiceprint,
    SpeakerVoiceprintRejection,
)
from app.writer.actions.voiceprints import (
    assign_voiceprints_identity_action,
    hold_voiceprints_action,
    merge_speaker_identities_action,
    name_speaker_voiceprint_action,
    reject_voiceprint_suggestion_action,
    update_voiceprint_matches_action,
    upsert_voiceprints_backfill_action,
)

MODEL_A = "model-a"
MODEL_B = "model-b"


def _b64() -> str:
    return base64.b64encode(struct.pack("<2f", 1.0, 0.0)).decode("ascii")


def _post(guid: str) -> int:
    feed = Feed.query.first()
    if feed is None:
        feed = Feed(title="F", rss_url="https://example.com/guards.xml")
        db.session.add(feed)
        db.session.flush()
    post = Post(
        guid=guid,
        title=guid,
        download_url=f"https://example.com/{guid}.mp3",
        feed_id=feed.id,
    )
    db.session.add(post)
    db.session.flush()
    return int(post.id)


def _identity(name: str) -> int:
    identity = SpeakerIdentity(name=name)
    db.session.add(identity)
    db.session.flush()
    return int(identity.id)


def _vp(
    post_id: int,
    label: str,
    identity_id: int | None = None,
    status: str | None = None,
    model: str = MODEL_A,
) -> int:
    row = SpeakerVoiceprint(
        post_id=post_id,
        speaker_label=label,
        model=model,
        space="s",
        dim=2,
        embedding=struct.pack("<2f", 1.0, 0.0),
        source="server",
        identity_id=identity_id,
        match_status=status,
    )
    db.session.add(row)
    db.session.flush()
    return int(row.id)


def _state(vp_id: int) -> tuple[int | None, str | None]:
    db.session.expire_all()
    row = db.session.get(SpeakerVoiceprint, vp_id)
    assert row is not None
    return row.identity_id, row.match_status


def _conflict_json(post_id: int, labels: list[str]) -> str:
    return "same_post_conflict:" + json.dumps(
        [{"post_id": post_id, "speaker_labels": labels}], separators=(",", ":")
    )


def test_assign_rejects_two_labels_in_one_post(app: Any) -> None:
    post_id = _post("a")
    a = _vp(post_id, "SPEAKER_00")
    b = _vp(post_id, "SPEAKER_01")
    with pytest.raises(ValueError) as exc:
        assign_voiceprints_identity_action(
            {"voiceprint_ids": [a, b], "identity_name": "Manny"}
        )
    assert str(exc.value) == _conflict_json(post_id, ["SPEAKER_00", "SPEAKER_01"])


def test_assign_conflicts_with_existing_verified_row(app: Any) -> None:
    post_id = _post("a")
    manny = _identity("Manny")
    _vp(post_id, "SPEAKER_00", manny, "verified")
    other = _vp(post_id, "SPEAKER_01")
    with pytest.raises(ValueError) as exc:
        assign_voiceprints_identity_action(
            {"voiceprint_ids": [other], "identity_name": "Manny"}
        )
    assert str(exc.value) == _conflict_json(post_id, ["SPEAKER_00", "SPEAKER_01"])


def test_assign_same_label_across_models_is_fine(app: Any) -> None:
    post_id = _post("a")
    a = _vp(post_id, "SPEAKER_00", model=MODEL_A)
    b = _vp(post_id, "SPEAKER_00", model=MODEL_B)
    result = assign_voiceprints_identity_action(
        {"voiceprint_ids": [a, b], "identity_name": "Manny"}
    )
    assert result["updated"] == 2


def test_assign_allow_same_post_ids_lets_it_through(app: Any) -> None:
    post_id = _post("a")
    a = _vp(post_id, "SPEAKER_00")
    b = _vp(post_id, "SPEAKER_01")
    result = assign_voiceprints_identity_action(
        {
            "voiceprint_ids": [a, b],
            "identity_name": "Manny",
            "allow_same_post_ids": [post_id],
        }
    )
    assert result["updated"] == 2


def test_assign_unknown_ids_error(app: Any) -> None:
    post_id = _post("a")
    a = _vp(post_id, "SPEAKER_00")
    with pytest.raises(ValueError, match=r"unknown voiceprint ids: \[9998, 9999\]"):
        assign_voiceprints_identity_action(
            {"voiceprint_ids": [a, 9998, 9999], "identity_name": "Manny"}
        )


def test_name_speaker_conflict_and_allow(app: Any) -> None:
    post_id = _post("a")
    manny = _identity("Manny")
    _vp(post_id, "SPEAKER_00", manny, "auto")
    _vp(post_id, "SPEAKER_01")
    db.session.commit()
    params = {
        "post_id": post_id,
        "speaker_label": "SPEAKER_01",
        "identity_name": "Manny",
    }
    with pytest.raises(ValueError) as exc:
        name_speaker_voiceprint_action(dict(params))
    assert str(exc.value) == _conflict_json(post_id, ["SPEAKER_00", "SPEAKER_01"])
    db.session.rollback()
    assert (
        name_speaker_voiceprint_action({**params, "allow_same_post_ids": [post_id]})[
            "updated"
        ]
        == 1
    )


def test_merge_conflict_and_allow(app: Any) -> None:
    post_id = _post("a")
    manny = _identity("Manny")
    noah = _identity("Noah")
    _vp(post_id, "SPEAKER_00", manny, "verified")
    _vp(post_id, "SPEAKER_01", noah, "verified")
    db.session.commit()
    with pytest.raises(ValueError) as exc:
        merge_speaker_identities_action(
            {"source_identity_id": noah, "target_identity_id": manny}
        )
    assert str(exc.value) == _conflict_json(post_id, ["SPEAKER_00", "SPEAKER_01"])
    db.session.rollback()
    result = merge_speaker_identities_action(
        {
            "source_identity_id": noah,
            "target_identity_id": manny,
            "allow_same_post_ids": [post_id],
        }
    )
    assert result["reassigned"] == 1


def _backfill_item(post_id: int, label: str, name: str, status: str) -> dict[str, Any]:
    return {
        "post_id": post_id,
        "speaker_label": label,
        "model": MODEL_B,
        "space": "s",
        "dim": 2,
        "embedding_b64": _b64(),
        "identity_name": name,
        "match_status": status,
    }


def test_backfill_downgrades_conflicting_rows_to_review(app: Any) -> None:
    post_id = _post("a")
    manny = _identity("Manny")
    _vp(post_id, "SPEAKER_00", manny, "verified")
    result = upsert_voiceprints_backfill_action(
        {
            "items": [
                _backfill_item(post_id, "SPEAKER_00", "Manny", "auto"),
                _backfill_item(post_id, "SPEAKER_01", "Manny", "auto"),
            ]
        }
    )
    assert result == {"upserted": 2, "downgraded_conflicts": 1}
    rows = {
        r.speaker_label: (r.identity_id, r.match_status)
        for r in SpeakerVoiceprint.query.filter_by(model=MODEL_B)
    }
    assert rows["SPEAKER_00"] == (manny, "auto")
    assert rows["SPEAKER_01"] == (manny, "review")


def test_update_matches_downgrades_and_leaves_held_rows(app: Any) -> None:
    post_id = _post("a")
    manny = _identity("Manny")
    _vp(post_id, "SPEAKER_00", manny, "verified")
    other = _vp(post_id, "SPEAKER_01", None, "unknown")
    held = _vp(post_id, "SPEAKER_02", None, "held")
    result = update_voiceprint_matches_action(
        {
            "updates": [
                {
                    "id": other,
                    "identity_id": manny,
                    "match_score": 0.9,
                    "match_status": "auto",
                },
                {
                    "id": held,
                    "identity_id": manny,
                    "match_score": 0.9,
                    "match_status": "auto",
                },
            ]
        }
    )
    assert result == {"updated": 1, "downgraded_conflicts": 1}
    assert _state(other) == (manny, "review")
    assert _state(held) == (None, "held")


def _match(vp_id: int, identity_id: int | None, status: str) -> dict[str, Any]:
    return {
        "id": vp_id,
        "identity_id": identity_id,
        "match_score": 0.9,
        "match_status": status,
    }


@pytest.mark.parametrize("promotion_first", [True, False])
@pytest.mark.parametrize("released_to", ["review", "unknown", "other"])
def test_update_matches_moves_identity_between_labels_in_any_order(
    app: Any, promotion_first: bool, released_to: str
) -> None:
    post_id = _post("a")
    manny = _identity("Manny")
    noah = _identity("Noah")
    old = _vp(post_id, "SPEAKER_00", manny, "auto")
    new = _vp(post_id, "SPEAKER_01", None, "unknown")
    release = {
        "review": _match(old, manny, "review"),
        "unknown": _match(old, None, "unknown"),
        "other": _match(old, noah, "auto"),
    }[released_to]
    updates = [_match(new, manny, "auto"), release]
    if not promotion_first:
        updates.reverse()
    assert update_voiceprint_matches_action({"updates": updates}) == {"updated": 2}
    assert _state(new) == (manny, "auto")
    assert _state(old) == (release["identity_id"], release["match_status"])


def test_update_matches_swaps_identities_between_labels(app: Any) -> None:
    post_id = _post("a")
    manny = _identity("Manny")
    noah = _identity("Noah")
    a = _vp(post_id, "SPEAKER_00", manny, "auto")
    b = _vp(post_id, "SPEAKER_01", noah, "auto")
    result = update_voiceprint_matches_action(
        {"updates": [_match(a, noah, "auto"), _match(b, manny, "auto")]}
    )
    assert result == {"updated": 2}
    assert _state(a) == (noah, "auto")
    assert _state(b) == (manny, "auto")


def test_update_matches_rejected_update_keeps_its_identity(app: Any) -> None:
    post_id = _post("a")
    manny = _identity("Manny")
    noah = _identity("Noah")
    old = _vp(post_id, "SPEAKER_00", manny, "auto")
    new = _vp(post_id, "SPEAKER_01", None, "unknown")
    db.session.add(SpeakerVoiceprintRejection(voiceprint_id=old, identity_id=noah))
    db.session.flush()
    result = update_voiceprint_matches_action(
        {"updates": [_match(new, manny, "auto"), _match(old, noah, "auto")]}
    )
    assert result == {"updated": 1, "downgraded_conflicts": 1}
    assert _state(old) == (manny, "auto")
    assert _state(new) == (manny, "review")


def test_backfill_keeps_held_identity_and_status(app: Any) -> None:
    post_id = _post("a")
    held = _vp(post_id, "SPEAKER_00", None, "held", model=MODEL_B)
    _identity("Manny")
    result = upsert_voiceprints_backfill_action(
        {"items": [_backfill_item(post_id, "SPEAKER_00", "Manny", "verified")]}
    )
    assert "downgraded_conflicts" not in result
    assert _state(held) == (None, "held")


def test_hold_clears_verified_row_and_records_rejection_only_when_asked(
    app: Any,
) -> None:
    post_id = _post("a")
    manny = _identity("Manny")
    a = _vp(post_id, "SPEAKER_00", manny, "verified")
    b = _vp(post_id, "SPEAKER_01", manny, "review")
    entry = lambda vp, status: {  # noqa: E731 - test helper
        "id": vp,
        "expected_identity_id": manny,
        "expected_status": status,
    }
    assert hold_voiceprints_action(
        {"voiceprints": [entry(a, "verified")], "record_rejection": False}
    ) == {"held": 1}
    assert SpeakerVoiceprintRejection.query.count() == 0
    assert hold_voiceprints_action(
        {"voiceprints": [entry(b, "review")], "record_rejection": True}
    ) == {"held": 1}
    assert [
        (r.voiceprint_id, r.identity_id) for r in SpeakerVoiceprintRejection.query
    ] == [(b, manny)]
    assert _state(a) == (None, "held")
    assert _state(b) == (None, "held")


def test_hold_mismatch_changes_nothing(app: Any) -> None:
    post_id = _post("a")
    manny = _identity("Manny")
    a = _vp(post_id, "SPEAKER_00", manny, "verified")
    b = _vp(post_id, "SPEAKER_01", manny, "auto")
    with pytest.raises(ValueError, match="hold_mismatch"):
        hold_voiceprints_action(
            {
                "voiceprints": [
                    {
                        "id": a,
                        "expected_identity_id": manny,
                        "expected_status": "verified",
                    },
                    {
                        "id": b,
                        "expected_identity_id": manny,
                        "expected_status": "verified",
                    },
                ],
                "record_rejection": True,
            }
        )
    assert _state(a) == (manny, "verified")
    assert _state(b) == (manny, "auto")
    assert SpeakerVoiceprintRejection.query.count() == 0


def test_held_voiceprint_can_be_named(app: Any) -> None:
    post_id = _post("a")
    manny = _identity("Manny")
    a = _vp(post_id, "SPEAKER_00", manny, "verified")
    hold_voiceprints_action(
        {
            "voiceprints": [
                {"id": a, "expected_identity_id": manny, "expected_status": "verified"}
            ],
            "record_rejection": False,
        }
    )
    assign_voiceprints_identity_action({"voiceprint_ids": [a], "identity_name": "Noah"})
    assert _state(a)[1] == "verified"
    named = name_speaker_voiceprint_action(
        {"post_id": post_id, "speaker_label": "SPEAKER_00", "identity_name": "Manny"}
    )
    assert named["updated"] == 1


def test_update_matches_skips_a_row_written_again_since_the_decision(app: Any) -> None:
    post_id = _post("a")
    manny = _identity("Manny")
    row = _vp(post_id, "SPEAKER_00", None, "unknown")
    stored = db.session.execute(
        text("SELECT created_at FROM speaker_voiceprint WHERE id = :id"), {"id": row}
    ).scalar_one()
    update = {
        **_match(row, manny, "auto"),
        "expected_post_id": post_id,
        "expected_speaker_label": "SPEAKER_00",
    }

    stale = {**update, "expected_created_at": "2020-01-01 00:00:00.000000"}
    assert update_voiceprint_matches_action({"updates": [stale]}) == {"updated": 0}
    assert _state(row) == (None, "unknown")

    current = {**update, "expected_created_at": stored}
    assert update_voiceprint_matches_action({"updates": [current]}) == {"updated": 1}
    assert _state(row) == (manny, "auto")


def test_reject_leaves_held_and_verified_rows(app: Any) -> None:
    post_id = _post("a")
    manny = _identity("Manny")
    held = _vp(post_id, "SPEAKER_00", None, "held")
    verified = _vp(post_id, "SPEAKER_01", manny, "verified")
    review = _vp(post_id, "SPEAKER_02", manny, "review")
    result = reject_voiceprint_suggestion_action(
        {"voiceprint_ids": [held, verified, review]}
    )
    assert result == {"updated": 1}
    assert _state(held) == (None, "held")
    assert _state(verified) == (manny, "verified")
    assert _state(review) == (None, "unknown")


@pytest.mark.parametrize("bad_id", [1.9, 1.0, True, None, "1.9", "1_0", 2**63])
def test_writer_refuses_ids_that_are_not_integers(app: Any, bad_id: Any) -> None:
    with pytest.raises(ValueError, match="voiceprint_ids must contain integers"):
        reject_voiceprint_suggestion_action({"voiceprint_ids": [bad_id]})
    with pytest.raises(ValueError, match="id is required"):
        update_voiceprint_matches_action({"updates": [_match(bad_id, None, "auto")]})
