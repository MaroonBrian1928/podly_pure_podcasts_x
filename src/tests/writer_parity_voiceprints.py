"""Differential parity cases for speaker voiceprint writer actions."""

from __future__ import annotations

import base64
import sqlite3
import struct
from datetime import datetime
from typing import Any

from app.writer.actions.voiceprints import time_ms
from app.writer.protocol import WriteCommand, WriteCommandType
from tests.writer_parity_fixtures import WriterParityPair

_VARIABLE_TIME = "<nondeterministic:timestamp>"

# case_id -> (stored windows JSON text, stored duration, guard windows, guard duration)
_CUT_GUARD_CASES: dict[str, tuple[str | None, float | None, Any, Any]] = {
    "voiceprints_backfill_same_cuts": ("[[10, 20.5]]", 90, [[10.0, 20.5]], 90.0),
    "voiceprints_backfill_sql_null_cuts": (None, None, None, None),
    "voiceprints_backfill_json_null_cuts": ("null", 90.5, None, 90.5),
    "voiceprints_backfill_changed_cuts": ("[[10, 20.5]]", 90, [[10.0, 21.0]], 90),
    "voiceprints_backfill_cuts_appeared": ("[]", 90, None, 90),
    "voiceprints_backfill_changed_duration": (None, 90, None, 90.5),
}

WRITER_DIFFERENTIAL_CASES: tuple[dict[str, Any], ...] = (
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
        "case_id": "voiceprints_assign_identity",
        "operation": "action",
        "action": "assign_voiceprints_identity",
        "owner_group": "voiceprints",
        "owner": "assign_voiceprints_identity",
        "source": "src/app/writer/actions/voiceprints.py:assign_voiceprints_identity_action",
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
    {
        "case_id": "voiceprints_update_matches_stale",
        "operation": "action",
        "action": "update_voiceprint_matches",
        "owner_group": "voiceprints",
        "owner": "update_voiceprint_matches",
        "source": "src/app/writer/actions/voiceprints.py:update_voiceprint_matches_action",
        "expected_result": {"updated": 1},
        "expected_matches": {911: (801, 0.91, "auto"), 912: (801, None, "verified")},
    },
    {
        "case_id": "voiceprints_backfill_keeps_identity",
        "operation": "action",
        "action": "upsert_voiceprints_backfill",
        "owner_group": "voiceprints",
        "owner": "upsert_voiceprints_backfill",
        "source": "src/app/writer/actions/voiceprints.py:upsert_voiceprints_backfill_action",
        "expected_result": {"upserted": 2},
        "expected_matches": {911: (802, 0.58, "review"), 912: (802, None, "auto")},
    },
    {
        "case_id": "voiceprints_backfill_same_cuts",
        "operation": "action",
        "action": "upsert_voiceprints_backfill",
        "owner_group": "voiceprints",
        "owner": "upsert_voiceprints_backfill",
        "source": "src/app/writer/actions/voiceprints.py:upsert_voiceprints_backfill_action",
        "expected_result": {"upserted": 1},
    },
    {
        "case_id": "voiceprints_backfill_sql_null_cuts",
        "operation": "action",
        "action": "upsert_voiceprints_backfill",
        "owner_group": "voiceprints",
        "owner": "upsert_voiceprints_backfill",
        "source": "src/app/writer/actions/voiceprints.py:upsert_voiceprints_backfill_action",
        "expected_result": {"upserted": 1},
    },
    {
        "case_id": "voiceprints_backfill_json_null_cuts",
        "operation": "action",
        "action": "upsert_voiceprints_backfill",
        "owner_group": "voiceprints",
        "owner": "upsert_voiceprints_backfill",
        "source": "src/app/writer/actions/voiceprints.py:upsert_voiceprints_backfill_action",
        "expected_result": {"upserted": 1},
    },
    {
        "case_id": "voiceprints_backfill_changed_cuts",
        "operation": "action",
        "action": "upsert_voiceprints_backfill",
        "owner_group": "voiceprints",
        "owner": "upsert_voiceprints_backfill",
        "source": "src/app/writer/actions/voiceprints.py:upsert_voiceprints_backfill_action",
        "expected_result": {"upserted": 0, "skipped": "changed"},
    },
    {
        "case_id": "voiceprints_backfill_cuts_appeared",
        "operation": "action",
        "action": "upsert_voiceprints_backfill",
        "owner_group": "voiceprints",
        "owner": "upsert_voiceprints_backfill",
        "source": "src/app/writer/actions/voiceprints.py:upsert_voiceprints_backfill_action",
        "expected_result": {"upserted": 0, "skipped": "changed"},
    },
    {
        "case_id": "voiceprints_backfill_changed_duration",
        "operation": "action",
        "action": "upsert_voiceprints_backfill",
        "owner_group": "voiceprints",
        "owner": "upsert_voiceprints_backfill",
        "source": "src/app/writer/actions/voiceprints.py:upsert_voiceprints_backfill_action",
        "expected_result": {"upserted": 0, "skipped": "changed"},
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
        "voiceprints_assign_identity",
        "voiceprints_reject_suggestion",
        "voiceprints_rename_identity",
        "voiceprints_merge_identities",
        "voiceprints_delete_feed",
        "voiceprints_update_matches_stale",
        "voiceprints_backfill_keeps_identity",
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


def _seed_cut_guard(pair: WriterParityPair, case_id: str) -> list[list[Any]]:
    """Store the case's cuts and return the post's labelled lines for the guard."""
    windows, duration, _, _ = _CUT_GUARD_CASES[case_id]
    post_id = pair.manifest.post_ids[1]
    _seed_both(
        pair,
        "UPDATE post SET removed_ad_windows=?, duration=? WHERE id=?",
        (windows, duration, post_id),
    )
    _seed_both(
        pair,
        """
        INSERT INTO transcript_segment(
            id, post_id, sequence_num, start_time, end_time, text, speaker_label
        ) VALUES (9901, ?, 9901, 1.5, 9.25, 'guard line', 'SPEAKER_00')
        """,
        (post_id,),
    )
    with sqlite3.connect(pair.python.db_path) as connection:
        rows = connection.execute(
            "SELECT id, sequence_num, speaker_label, start_time, end_time "
            "FROM transcript_segment WHERE post_id=? AND speaker_label IS NOT NULL",
            (post_id,),
        ).fetchall()
    return sorted([r[0], r[1], r[2], time_ms(r[3]), time_ms(r[4])] for r in rows)


def _backfill_item(post_id: int, label: str, model: str) -> dict[str, Any]:
    return {
        "post_id": post_id,
        "speaker_label": label,
        "model": model,
        "space": "wespeaker-resnet34-lm",
        "dim": 4,
        "embedding_b64": _sample_embedding_b64((0.0, 1.0, 0.0, 0.0)),
        "clean_seconds": 30.5,
    }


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


def _stale_write_params(case_id: str, pair: WriterParityPair) -> dict[str, Any]:
    post_id = pair.manifest.post_ids[1]
    if case_id == "voiceprints_update_matches_stale":
        applied = {
            "id": 911,
            "identity_id": 801,
            "match_score": 0.91,
            "match_status": "auto",
            "expected_post_id": post_id,
            "expected_speaker_label": "SPEAKER_00",
            "expected_identity_name": "Host Alice",
        }
        return {
            "updates": [
                applied,
                # Each of these would overwrite the row above if applied.
                {
                    "id": 911,
                    "identity_id": 899,
                    "match_score": 0.95,
                    "match_status": "auto",
                },
                {**applied, "match_score": 0.95, "expected_post_id": post_id + 1},
                {
                    **applied,
                    "match_score": 0.95,
                    "expected_speaker_label": "SPEAKER_07",
                },
                {**applied, "match_score": 0.95, "expected_identity_name": "Bob"},
                {
                    "id": 911,
                    "identity_id": None,
                    "match_score": 0.1,
                    "match_status": "unknown",
                    "expected_speaker_label": "SPEAKER_07",
                },
            ]
        }
    if case_id == "voiceprints_backfill_keeps_identity":
        model = "pyannote/speaker-diarization-3.1:speaker-embeddings"
        return {
            "items": [
                _backfill_item(post_id, "SPEAKER_00", model),
                {
                    **_backfill_item(post_id, "SPEAKER_01", model),
                    "identity_name": "Host Alice Dup",
                    "match_status": "auto",
                },
            ]
        }
    if case_id in _CUT_GUARD_CASES:
        lines = _seed_cut_guard(pair, case_id)
        _, _, guard_windows, guard_duration = _CUT_GUARD_CASES[case_id]
        return {
            "items": [_backfill_item(post_id, "SPEAKER_00", "m")],
            "require_unchanged": {
                "post_id": post_id,
                "segments": lines,
                "removed_ad_windows": guard_windows,
                "duration": guard_duration,
            },
        }
    raise AssertionError(f"Unknown voiceprint parity case {case_id}")


def build_writer_voiceprints_case(
    case_id: str, pair: WriterParityPair
) -> tuple[dict[str, Any], WriteCommand]:
    case = next(
        item for item in WRITER_DIFFERENTIAL_CASES if item["case_id"] == case_id
    )
    _seed_preconditions(pair, case_id)
    if case_id == "voiceprints_update_matches":
        _seed_update_matches_rejection(pair)
    if case_id == "voiceprints_delete_feed":
        _seed_other_feed_voiceprint(pair)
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
    elif case_id == "voiceprints_assign_identity":
        params = {
            "voiceprint_ids": [911, 912],
            "identity_name": "Host Assigned",
        }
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
        params = _stale_write_params(case_id, pair)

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
    if "expected_result" in case:
        assert observation["python_data"] == case["expected_result"], case["case_id"]
    if "expected_matches" in case:
        with sqlite3.connect(observation["pair"].python.db_path) as connection:
            stored = {
                row[0]: row[1:]
                for row in connection.execute(
                    "SELECT id, identity_id, match_score, match_status "
                    "FROM speaker_voiceprint"
                )
            }
        assert stored == case["expected_matches"], case["case_id"]
