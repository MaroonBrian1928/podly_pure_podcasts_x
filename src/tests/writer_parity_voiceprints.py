"""Differential parity cases for speaker voiceprint writer actions."""

from __future__ import annotations

import base64
import sqlite3
import struct
from collections.abc import Callable
from datetime import datetime
from typing import Any

from app.writer.protocol import WriteCommand, WriteCommandType
from tests.writer_parity_fixtures import WriterParityPair

_VARIABLE_TIME = "<nondeterministic:timestamp>"

WRITER_DIFFERENTIAL_CASES = (
    {
        "case_id": "voiceprints_replace_server_voiceprints",
        "operation": "action",
        "action": "replace_server_voiceprints",
        "owner_group": "voiceprints",
        "owner": "replace_server_voiceprints",
        "source": "src/app/writer/actions/voiceprints.py:replace_server_voiceprints_action",
    },
    {
        "case_id": "voiceprints_upsert_backfill",
        "operation": "action",
        "action": "upsert_voiceprints_backfill",
        "owner_group": "voiceprints",
        "owner": "upsert_voiceprints_backfill",
        "source": "src/app/writer/actions/voiceprints.py:upsert_voiceprints_backfill_action",
    },
    {
        "case_id": "voiceprints_name_speaker",
        "operation": "action",
        "action": "name_speaker_voiceprint",
        "owner_group": "voiceprints",
        "owner": "name_speaker_voiceprint",
        "source": "src/app/writer/actions/voiceprints.py:name_speaker_voiceprint_action",
    },
    {
        "case_id": "voiceprints_update_matches",
        "operation": "action",
        "action": "update_voiceprint_matches",
        "owner_group": "voiceprints",
        "owner": "update_voiceprint_matches",
        "source": "src/app/writer/actions/voiceprints.py:update_voiceprint_matches_action",
    },
    {
        "case_id": "voiceprints_update_matches_reassign",
        "operation": "action",
        "action": "update_voiceprint_matches",
        "owner_group": "voiceprints",
        "owner": "update_voiceprint_matches",
        "source": "src/app/writer/actions/voiceprints.py:update_voiceprint_matches_action",
    },
    {
        "case_id": "voiceprints_assign_identity",
        "operation": "action",
        "action": "assign_voiceprints_identity",
        "owner_group": "voiceprints",
        "owner": "assign_voiceprints_identity",
        "source": "src/app/writer/actions/voiceprints.py:assign_voiceprints_identity_action",
    },
    {
        "case_id": "voiceprints_assign_conflict",
        "operation": "action",
        "action": "assign_voiceprints_identity",
        "owner_group": "voiceprints",
        "owner": "assign_voiceprints_identity",
        "source": "src/app/writer/actions/voiceprints.py:assign_voiceprints_identity_action",
        "expect_success": False,
        "expected_error": 'same_post_conflict:[{"post_id":POST,"speaker_labels":["SPEAKER_00","SPEAKER_01"]}]',
    },
    {
        "case_id": "voiceprints_hold",
        "operation": "action",
        "action": "hold_voiceprints",
        "owner_group": "voiceprints",
        "owner": "hold_voiceprints",
        "source": "src/app/writer/actions/voiceprints.py:hold_voiceprints_action",
    },
    {
        "case_id": "voiceprints_hold_mismatch",
        "operation": "action",
        "action": "hold_voiceprints",
        "owner_group": "voiceprints",
        "owner": "hold_voiceprints",
        "source": "src/app/writer/actions/voiceprints.py:hold_voiceprints_action",
        "expect_success": False,
        "expected_error": "hold_mismatch: voiceprint 912 expected identity 802 status verified, found identity 801 status verified",
    },
    {
        "case_id": "voiceprints_reject_suggestion",
        "operation": "action",
        "action": "reject_voiceprint_suggestion",
        "owner_group": "voiceprints",
        "owner": "reject_voiceprint_suggestion",
        "source": "src/app/writer/actions/voiceprints.py:reject_voiceprint_suggestion_action",
    },
    {
        "case_id": "voiceprints_rename_identity",
        "operation": "action",
        "action": "rename_speaker_identity",
        "owner_group": "voiceprints",
        "owner": "rename_speaker_identity",
        "source": "src/app/writer/actions/voiceprints.py:rename_speaker_identity_action",
    },
    {
        "case_id": "voiceprints_merge_identities",
        "operation": "action",
        "action": "merge_speaker_identities",
        "owner_group": "voiceprints",
        "owner": "merge_speaker_identities",
        "source": "src/app/writer/actions/voiceprints.py:merge_speaker_identities_action",
    },
    {
        "case_id": "voiceprints_delete_feed",
        "operation": "action",
        "action": "delete_feed_voiceprints",
        "owner_group": "voiceprints",
        "owner": "delete_feed_voiceprints",
        "source": "src/app/writer/actions/voiceprints.py:delete_feed_voiceprints_action",
    },
)


def _sample_embedding_bytes(values: tuple[float, ...]) -> bytes:
    return struct.pack(f"<{len(values)}f", *values)


def _sample_embedding_b64(values: tuple[float, ...]) -> str:
    return base64.b64encode(_sample_embedding_bytes(values)).decode("ascii")


def _seed_both(pair: WriterParityPair, sql: str, params: tuple[Any, ...] = ()) -> None:
    for backend in (pair.python, pair.rust):
        with sqlite3.connect(backend.db_path) as connection:
            connection.execute(sql, params)
            connection.commit()


def _seed_preconditions(pair: WriterParityPair, case_id: str) -> None:
    post_id = pair.manifest.post_ids[1]
    blob = _sample_embedding_bytes((1.0, 0.0, 0.0, 0.0))
    now = "2026-01-01 00:00:00.000000"

    if case_id == "voiceprints_replace_server_voiceprints":
        # Seed an old server voiceprint (should be replaced) and a backfill one (should remain).
        _seed_both(
            pair,
            """
            INSERT INTO speaker_voiceprint(
                id, post_id, speaker_label, model, space, dim, embedding,
                clean_seconds, source, identity_id, match_score, match_status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                901,
                post_id,
                "SPEAKER_OLD",
                "pyannote/speaker-diarization-3.1:speaker-embeddings",
                "wespeaker-resnet34-lm",
                4,
                blob,
                None,
                "server",
                None,
                None,
                None,
                now,
            ),
        )
        _seed_both(
            pair,
            """
            INSERT INTO speaker_voiceprint(
                id, post_id, speaker_label, model, space, dim, embedding,
                clean_seconds, source, identity_id, match_score, match_status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                902,
                post_id,
                "SPEAKER_KEEP",
                "pyannote/wespeaker-voxceleb-resnet34-LM",
                "wespeaker-resnet34-lm",
                4,
                blob,
                12.5,
                "backfill",
                None,
                None,
                None,
                now,
            ),
        )
    elif case_id in (
        "voiceprints_name_speaker",
        "voiceprints_update_matches",
        "voiceprints_update_matches_reassign",
        "voiceprints_assign_identity",
        "voiceprints_assign_conflict",
        "voiceprints_hold",
        "voiceprints_hold_mismatch",
        "voiceprints_reject_suggestion",
        "voiceprints_rename_identity",
        "voiceprints_merge_identities",
        "voiceprints_delete_feed",
    ):
        _seed_both(
            pair,
            "INSERT INTO speaker_identity(id, name, created_at) VALUES (?, ?, ?)",
            (801, "Host Alice", now),
        )
        _seed_both(
            pair,
            "INSERT INTO speaker_identity(id, name, created_at) VALUES (?, ?, ?)",
            (802, "Host Alice Dup", now),
        )
        _seed_both(
            pair,
            """
            INSERT INTO speaker_voiceprint(
                id, post_id, speaker_label, model, space, dim, embedding,
                clean_seconds, source, identity_id, match_score, match_status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                911,
                post_id,
                "SPEAKER_00",
                "pyannote/speaker-diarization-3.1:speaker-embeddings",
                "wespeaker-resnet34-lm",
                4,
                blob,
                None,
                "server",
                802,
                0.58,
                "review",
                now,
            ),
        )
        _seed_both(
            pair,
            """
            INSERT INTO speaker_voiceprint(
                id, post_id, speaker_label, model, space, dim, embedding,
                clean_seconds, source, identity_id, match_score, match_status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                912,
                post_id,
                "SPEAKER_01",
                "pyannote/speaker-diarization-3.1:speaker-embeddings",
                "wespeaker-resnet34-lm",
                4,
                blob,
                None,
                "server",
                801,
                None,
                "verified",
                now,
            ),
        )


def _seed_update_matches_rejection(pair: WriterParityPair) -> None:
    # Row 911 was rejected for identity 802; a match update to 802 must not apply.
    _seed_both(
        pair,
        "INSERT INTO speaker_voiceprint_rejection(voiceprint_id, identity_id) VALUES (?, ?)",
        (911, 802),
    )


def _seed_update_matches_reassign(pair: WriterParityPair) -> None:
    now = "2026-01-01 00:00:00.000000"
    for identity_id in range(803, 807):
        _seed_both(
            pair,
            "INSERT INTO speaker_identity(id, name, created_at) VALUES (?, ?, ?)",
            (identity_id, f"Person {identity_id}", now),
        )
    for vp_id, identity_id, status in (
        (921, 803, "auto"),
        (922, None, "unknown"),
        (923, 804, "auto"),
        (924, None, "unknown"),
        (925, 805, "auto"),
        (926, 806, "auto"),
        (927, None, "unknown"),
        (928, None, "held"),
    ):
        _seed_both(
            pair,
            """
            INSERT INTO speaker_voiceprint(
                id, post_id, speaker_label, model, space, dim, embedding,
                clean_seconds, source, identity_id, match_score, match_status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                vp_id,
                pair.manifest.post_ids[1],
                f"SPEAKER_{vp_id}",
                "pyannote/speaker-diarization-3.1:speaker-embeddings",
                "wespeaker-resnet34-lm",
                4,
                _sample_embedding_bytes((1.0, 0.0, 0.0, 0.0)),
                None,
                "server",
                identity_id,
                None,
                status,
                now,
            ),
        )


def _seed_other_feed_voiceprint(pair: WriterParityPair) -> None:
    # A rejection on the deleted show's voiceprint, and a voiceprint on the
    # other show that must survive.
    _seed_both(
        pair,
        "INSERT INTO speaker_voiceprint_rejection(voiceprint_id, identity_id) VALUES (?, ?)",
        (911, 801),
    )
    _seed_both(
        pair,
        """
        INSERT INTO speaker_voiceprint(
            id, post_id, speaker_label, model, space, dim, embedding,
            clean_seconds, source, identity_id, match_score, match_status, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            913,
            pair.manifest.post_ids[0],
            "SPEAKER_00",
            "pyannote/speaker-diarization-3.1:speaker-embeddings",
            "wespeaker-resnet34-lm",
            4,
            _sample_embedding_bytes((1.0, 0.0, 0.0, 0.0)),
            None,
            "backfill",
            None,
            None,
            None,
            "2026-01-01 00:00:00.000000",
        ),
    )


_EXTRA_SEEDS: dict[str, Callable[[WriterParityPair], None]] = {
    "voiceprints_update_matches": _seed_update_matches_rejection,
    "voiceprints_update_matches_reassign": _seed_update_matches_reassign,
    "voiceprints_delete_feed": _seed_other_feed_voiceprint,
}

_GUARD_CASE_PARAMS: dict[str, dict[str, Any]] = {
    "voiceprints_update_matches_reassign": {
        "updates": [
            {
                "id": vp_id,
                "identity_id": identity_id,
                "match_score": 0.9,
                "match_status": status,
            }
            for vp_id, identity_id, status in (
                # Promotion before the demotion that frees 803.
                (922, 803, "auto"),
                (921, 803, "review"),
                # Demotion first.
                (923, None, "unknown"),
                (924, 804, "auto"),
                # Two labels swap identities.
                (925, 806, "auto"),
                (926, 805, "auto"),
                # 801 is verified on another label; 928 is held.
                (927, 801, "auto"),
                (928, 803, "auto"),
            )
        ],
    },
    "voiceprints_assign_conflict": {
        "voiceprint_ids": [911, 912],
        "identity_name": "Host Assigned",
    },
    "voiceprints_hold": {
        "voiceprints": [
            {"id": 911, "expected_identity_id": 802, "expected_status": "review"},
            {"id": 912, "expected_identity_id": 801, "expected_status": "verified"},
        ],
        "record_rejection": True,
    },
    "voiceprints_hold_mismatch": {
        "voiceprints": [
            {"id": 911, "expected_identity_id": 802, "expected_status": "review"},
            {"id": 912, "expected_identity_id": 802, "expected_status": "verified"},
        ],
        "record_rejection": True,
    },
}


def _guard_case_params(case_id: str, post_id: int) -> dict[str, Any]:
    if case_id == "voiceprints_assign_identity":
        # Both labels of the post are named on purpose, so the post is allowed.
        return {
            "voiceprint_ids": [911, 912],
            "identity_name": "Host Assigned",
            "allow_same_post_ids": [post_id],
        }
    return _GUARD_CASE_PARAMS[case_id]


def build_writer_voiceprints_case(
    case_id: str, pair: WriterParityPair
) -> tuple[dict[str, Any], WriteCommand]:
    case = next(
        item for item in WRITER_DIFFERENTIAL_CASES if item["case_id"] == case_id
    )
    _seed_preconditions(pair, case_id)
    if extra_seed := _EXTRA_SEEDS.get(case_id):
        extra_seed(pair)
    post_id = pair.manifest.post_ids[1]

    if case_id == "voiceprints_replace_server_voiceprints":
        params: dict[str, Any] = {
            "post_id": post_id,
            "model": "pyannote/speaker-diarization-3.1:speaker-embeddings",
            "space": "wespeaker-resnet34-lm",
            "voiceprints": [
                {
                    "speaker_label": "SPEAKER_00",
                    "dim": 4,
                    "embedding_b64": _sample_embedding_b64((0.0, 1.0, 0.0, 0.0)),
                    "clean_seconds": None,
                },
            ],
        }
    elif case_id == "voiceprints_upsert_backfill":
        params = {
            "items": [
                {
                    "post_id": post_id,
                    "speaker_label": "SPEAKER_00",
                    "model": "pyannote/wespeaker-voxceleb-resnet34-LM",
                    "space": "wespeaker-resnet34-lm",
                    "dim": 4,
                    "embedding_b64": _sample_embedding_b64((1.0, 0.0, 0.0, 0.0)),
                    "clean_seconds": 30.5,
                    "identity_name": "Host Bob",
                    "match_status": "verified",
                },
                {
                    "post_id": post_id,
                    "speaker_label": "SPEAKER_01",
                    "model": "pyannote/wespeaker-voxceleb-resnet34-LM",
                    "space": "wespeaker-resnet34-lm",
                    "dim": 4,
                    "embedding_b64": _sample_embedding_b64((0.0, 1.0, 0.0, 0.0)),
                    "clean_seconds": None,
                    "identity_name": None,
                    "match_status": None,
                },
                {
                    "post_id": post_id,
                    "speaker_label": "SPEAKER_02",
                    "model": "pyannote/wespeaker-voxceleb-resnet34-LM",
                    "space": "wespeaker-resnet34-lm",
                    "dim": 4,
                    "embedding_b64": _sample_embedding_b64((0.0, 0.0, 1.0, 0.0)),
                    "clean_seconds": 15.0,
                    "identity_name": "Guest Suggestion",
                    "match_status": "review",
                },
            ]
        }
    elif case_id == "voiceprints_name_speaker":
        params = {
            "post_id": post_id,
            "speaker_label": "SPEAKER_00",
            "identity_name": "Host Carol",
            "model": None,
        }
    elif case_id == "voiceprints_update_matches":
        params = {
            "updates": [
                {
                    "id": 911,
                    "identity_id": 801,
                    "match_score": 0.91,
                    "match_status": "auto",
                },
                {
                    # Rejected pair (911, 802): skipped, so 911 stays on 801.
                    "id": 911,
                    "identity_id": 802,
                    "match_score": 0.95,
                    "match_status": "auto",
                },
                {
                    # Verified row 912 must be untouched by update_voiceprint_matches.
                    "id": 912,
                    "identity_id": None,
                    "match_score": 0.12,
                    "match_status": "unknown",
                },
            ]
        }
    elif case_id in _GUARD_CASE_PARAMS or case_id == "voiceprints_assign_identity":
        params = _guard_case_params(case_id, post_id)
    elif case_id == "voiceprints_reject_suggestion":
        params = {
            "voiceprint_ids": [911, 912],
        }
    elif case_id == "voiceprints_rename_identity":
        params = {
            "identity_id": 801,
            "new_name": "Alice Renamed",
        }
    elif case_id == "voiceprints_delete_feed":
        params = {"feed_id": pair.manifest.feed_ids[1]}
    elif case_id == "voiceprints_merge_identities":
        params = {
            "source_identity_id": 802,
            "target_identity_id": 801,
        }
    else:
        raise AssertionError(f"Unknown voiceprint parity case {case_id}")

    action = case["action"]
    operation = {"operation": "action", "action": action, "params": params}
    command = WriteCommand(
        id=f"parity-{case_id}",
        type=WriteCommandType.ACTION,
        model=None,
        data={"action": action, "params": params},
    )
    return operation, command


def _normalize_projection(
    rows: dict[str, list[tuple[Any, ...]]],
) -> dict[str, list[tuple[Any, ...]]]:
    normalized: dict[str, list[tuple[Any, ...]]] = {}
    for table, table_rows in rows.items():
        if table in ("speaker_identity", "speaker_voiceprint"):
            cleaned: list[tuple[Any, ...]] = []
            for row in table_rows:
                values = list(row)
                if values and isinstance(values[-1], str):
                    datetime.fromisoformat(values[-1])
                    values[-1] = _VARIABLE_TIME
                cleaned.append(tuple(values))
            normalized[table] = cleaned
        else:
            normalized[table] = table_rows
    return normalized


def assert_writer_voiceprints_parity(observation: dict[str, Any]) -> None:
    case = observation["case"]
    if not case.get("expect_success", True):
        expected = case["expected_error"].replace(
            "POST", str(observation["pair"].manifest.post_ids[1])
        )
        assert observation["python_success"] is False
        assert observation["rust_success"] is False
        assert expected in str(observation["python_error"])
        assert expected in str(observation["rust_error"])
        assert observation["python_rows"] == observation["python_before"]
        assert observation["rust_rows"] == observation["rust_before"]
        return
    assert observation["python_success"] is True, observation["python_error"]
    assert observation["rust_success"] is True, observation["rust_error"]
    assert observation["rust_result"] == observation["python_data"], {
        "case_id": case["case_id"],
        "python_result": observation["python_data"],
        "rust_result": observation["rust_result"],
    }
    assert _normalize_projection(observation["rust_rows"]) == _normalize_projection(
        observation["python_rows"]
    ), f"database effects differ for {case['case_id']}"
