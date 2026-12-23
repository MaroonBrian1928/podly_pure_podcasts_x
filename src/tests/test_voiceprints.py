"""Tests for speaker voiceprint extraction, persistence, matching, CLI, and stats API."""

from __future__ import annotations

import json
import logging
import math
import os
import random
import sqlite3
import struct
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask
from flask_migrate import downgrade as alembic_downgrade
from flask_migrate import upgrade as alembic_upgrade

from app.extensions import db, migrate
from app.models import (
    Feed,
    Post,
    SpeakerIdentity,
    SpeakerVoiceprint,
    SpeakerVoiceprintRejection,
    TranscriptSegment,
)
from app.routes.post_routes import post_bp
from app.voiceprints_cli import import_voiceprints_jsonl
from app.voiceprints_cli import register_cli as register_voiceprints_cli
from podcast_processor import voiceprints as voiceprints_module
from podcast_processor.transcribe import (
    OpenAIWhisperTranscriber,
    Segment,
    SpeakerEmbeddingPayload,
    Transcriber,
)
from podcast_processor.transcription_manager import TranscriptionManager
from podcast_processor.voiceprints import (
    CANONICAL_WESPEAKER_SPACE,
    GalleryVector,
    MatchCandidate,
    UnknownClusterNode,
    VoiceprintMatchConfig,
    canonical_space,
    cosine_similarity,
    default_unknown_group_centroid_floor,
    group_unknown_voiceprints,
    match_post_voiceprints,
    match_single_voiceprint,
    pack_embedding,
    score_against_identity,
    unpack_embedding,
)
from shared.config import Config, OutputConfig, ProcessingConfig, RemoteWhisperConfig


def _unit_2d(angle_rad: float) -> tuple[float, float]:
    return (math.cos(angle_rad), math.sin(angle_rad))


def _vec_with_cos(target_cos: float, dim: int = 4) -> tuple[float, ...]:
    """Return a unit vector whose cosine with (1, 0, ...) is target_cos."""
    sin_val = math.sqrt(max(0.0, 1.0 - target_cos * target_cos))
    return (target_cos, sin_val) + (0.0,) * (dim - 2)


def _make_test_app(tmp_path: Path) -> Flask:
    db_file = tmp_path / "voiceprints_test.db"
    app = Flask(__name__)
    app.config["TESTING"] = True
    app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{db_file}"
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    db.init_app(app)
    migrations_dir = str(Path(__file__).resolve().parents[1] / "migrations")
    migrate.init_app(app, db, directory=migrations_dir)
    app.register_blueprint(post_bp)
    register_voiceprints_cli(app)
    return app


def _seed_feed_and_posts(count: int = 2) -> list[Post]:
    feed = Feed(title="Voiceprint Feed", rss_url="https://example.com/vp.xml")
    db.session.add(feed)
    db.session.flush()
    posts: list[Post] = []
    for idx in range(count):
        post = Post(
            feed_id=feed.id,
            guid=f"vp-guid-{idx + 1}",
            download_url=f"https://example.com/ep{idx + 1}.mp3",
            title=f"Episode {idx + 1}",
            whitelisted=True,
        )
        db.session.add(post)
        posts.append(post)
    db.session.commit()
    return posts


# ---------------------------------------------------------------------------
# 1. Transcriber parsing (present / absent / malformed)
# ---------------------------------------------------------------------------


def test_extract_speaker_embeddings_present_dict() -> None:
    payload = OpenAIWhisperTranscriber.extract_speaker_embeddings_from_transcription(
        {
            "segments": [],
            "speaker_embeddings": {
                "SPEAKER_00": [3.0, 4.0],
                "SPEAKER_01": [0.0, 5.0],
            },
            "speaker_embedding_model": "pyannote/speaker-diarization-3.1:speaker-embeddings",
        },
        logger=logging.getLogger("test_voiceprints"),
    )
    assert payload is not None
    assert payload.model == "pyannote/speaker-diarization-3.1:speaker-embeddings"
    assert payload.embeddings == {
        "SPEAKER_00": [3.0, 4.0],
        "SPEAKER_01": [0.0, 5.0],
    }


def test_extract_speaker_embeddings_present_model_extra_object() -> None:
    response_obj = SimpleNamespace(
        segments=[],
        model_extra={
            "speaker_embeddings": {"SPEAKER_00": [1.0, 2.0, 3.0]},
            "speaker_embedding_model": "speakrs/avencera-speakrs-models@a785ebd:wespeaker-resnet34-LM:chunk-cluster-mean",
        },
    )
    payload = OpenAIWhisperTranscriber.extract_speaker_embeddings_from_transcription(
        response_obj,
        logger=logging.getLogger("test_voiceprints"),
    )
    assert payload is not None
    assert (
        payload.model
        == "speakrs/avencera-speakrs-models@a785ebd:wespeaker-resnet34-LM:chunk-cluster-mean"
    )
    assert payload.embeddings == {"SPEAKER_00": [1.0, 2.0, 3.0]}


def test_extract_speaker_embeddings_absent() -> None:
    payload = OpenAIWhisperTranscriber.extract_speaker_embeddings_from_transcription(
        {"segments": [{"start": 0.0, "end": 1.0, "text": "hello"}]},
        logger=logging.getLogger("test_voiceprints"),
    )
    assert payload is None


@pytest.mark.parametrize(
    "response",
    [
        {"speaker_embeddings": "not-a-dict", "speaker_embedding_model": "m"},
        {"speaker_embeddings": {"SPEAKER_00": [1.0, 2.0]}},
        {
            "speaker_embeddings": {"SPEAKER_00": [1.0, 2.0]},
            "speaker_embedding_model": "   ",
        },
        {
            "speaker_embeddings": {"SPEAKER_00": [0.0, 0.0]},
            "speaker_embedding_model": "m",
        },
        {
            "speaker_embeddings": {"SPEAKER_00": [float("nan"), 1.0]},
            "speaker_embedding_model": "m",
        },
        {
            "speaker_embeddings": {"SPEAKER_00": [True, False]},
            "speaker_embedding_model": "m",
        },
        {
            "speaker_embeddings": {"SPEAKER_00": []},
            "speaker_embedding_model": "m",
        },
    ],
)
def test_extract_speaker_embeddings_malformed_ignored_with_debug_log(
    response: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    test_logger = logging.getLogger("test_voiceprints_malformed")
    with caplog.at_level(logging.DEBUG, logger="test_voiceprints_malformed"):
        payload = (
            OpenAIWhisperTranscriber.extract_speaker_embeddings_from_transcription(
                response, logger=test_logger
            )
        )
    assert payload is None
    assert any(record.levelno == logging.DEBUG for record in caplog.records)


def test_extract_speaker_embeddings_partial_malformed_keeps_valid_entries() -> None:
    payload = OpenAIWhisperTranscriber.extract_speaker_embeddings_from_transcription(
        {
            "speaker_embeddings": {
                "SPEAKER_00": [1.0, 0.0],
                "SPEAKER_BAD": ["not-a-float"],
                "SPEAKER_ZERO": [0.0, 0.0],
            },
            "speaker_embedding_model": "pyannote/speaker-diarization-3.1:speaker-embeddings",
        },
        logger=logging.getLogger("test_voiceprints"),
    )
    assert payload is not None
    assert payload.embeddings == {"SPEAKER_00": [1.0, 0.0]}


def test_openai_transcriber_carries_embeddings_out_of_transcribe(
    tmp_path: Path,
) -> None:
    audio_file = tmp_path / "ep.mp3"
    chunk_dir = tmp_path / "ep.mp3_parts"
    chunk_dir.mkdir()
    chunk_file = chunk_dir / "chunk0.mp3"
    audio_file.write_bytes(b"audio")
    chunk_file.write_bytes(b"chunk")

    transcriber = OpenAIWhisperTranscriber(
        logging.getLogger("test_voiceprints"),
        RemoteWhisperConfig(
            api_key="test-key",
            diarize=True,
            speaker_embeddings=True,
        ),
    )
    transcriber.openai_client = MagicMock()
    transcriber.openai_client.audio.transcriptions.create.return_value = {
        "segments": [
            {"start": 0.0, "end": 5.0, "text": "Hi", "speaker": "SPEAKER_00"},
        ],
        "speaker_embeddings": {"SPEAKER_00": [3.0, 4.0]},
        "speaker_embedding_model": "pyannote/speaker-diarization-3.1:speaker-embeddings",
    }

    with patch(
        "podcast_processor.transcribe.split_audio",
        return_value=[(chunk_file, 0)],
    ):
        segments = transcriber.transcribe(str(audio_file))

    assert len(segments) == 1
    assert segments[0].speaker_label == "SPEAKER_00"
    assert transcriber.last_speaker_embeddings == SpeakerEmbeddingPayload(
        model="pyannote/speaker-diarization-3.1:speaker-embeddings",
        embeddings={"SPEAKER_00": [3.0, 4.0]},
    )


def test_openai_transcriber_reconciles_chunk_local_speaker_labels(
    tmp_path: Path,
) -> None:
    audio_file = tmp_path / "ep.mp3"
    chunk_dir = tmp_path / "ep.mp3_parts"
    chunk_dir.mkdir()
    chunks = [chunk_dir / f"chunk{i}.mp3" for i in range(2)]
    audio_file.write_bytes(b"audio")
    for chunk in chunks:
        chunk.write_bytes(b"chunk")
    transcriber = OpenAIWhisperTranscriber(
        logging.getLogger("test_voiceprints"),
        RemoteWhisperConfig(api_key="test-key", diarize=True, speaker_embeddings=True),
    )
    transcriber.openai_client = MagicMock()
    transcriber.openai_client.audio.transcriptions.create.side_effect = [
        {
            "segments": [
                {"start": 0.0, "end": 5.0, "text": "Alice", "speaker": "SPEAKER_00"},
            ],
            "speaker_embeddings": {"SPEAKER_00": [1.0, 0.0]},
            "speaker_embedding_model": "model",
        },
        {
            "segments": [
                {"start": 0.0, "end": 5.0, "text": "Bob", "speaker": "SPEAKER_00"},
                {"start": 5.0, "end": 10.0, "text": "Alice", "speaker": "SPEAKER_01"},
            ],
            "speaker_embeddings": {
                "SPEAKER_00": [0.0, 1.0],
                "SPEAKER_01": [1.0, 0.0],
            },
            "speaker_embedding_model": "model",
        },
    ]
    with patch(
        "podcast_processor.transcribe.split_audio",
        return_value=[(chunks[0], 0), (chunks[1], 5000)],
    ):
        segments = transcriber.transcribe(str(audio_file))
    assert [seg.speaker_label for seg in segments] == [
        "SPEAKER_00",
        "SPEAKER_01",
        "SPEAKER_00",
    ]
    assert transcriber.last_speaker_embeddings == SpeakerEmbeddingPayload(
        model="model",
        embeddings={"SPEAKER_00": [1.0, 0.0], "SPEAKER_01": [0.0, 1.0]},
    )


@pytest.mark.parametrize(
    ("chunk_embeddings", "expected_labels", "expected_embeddings"),
    [
        (
            [None, None, None],
            ["SPEAKER_00", "SPEAKER_01"] * 3,
            None,
        ),
        (
            [
                {"SPEAKER_00": [1.0, 0.0], "SPEAKER_01": [0.0, 1.0]},
                {"SPEAKER_00": [0.0, 1.0], "SPEAKER_01": [1.0, 0.0]},
                {"SPEAKER_00": [1.0, 0.0], "SPEAKER_01": [0.0, 1.0]},
            ],
            [
                "SPEAKER_00",
                "SPEAKER_01",
                "SPEAKER_01",
                "SPEAKER_00",
                "SPEAKER_00",
                "SPEAKER_01",
            ],
            {"SPEAKER_00": [1.0, 0.0], "SPEAKER_01": [0.0, 1.0]},
        ),
        (
            # The first chunk cannot be linked to the later ones, so its
            # speakers must not share a label with theirs.
            [
                None,
                {"SPEAKER_00": [1.0, 0.0], "SPEAKER_01": [0.0, 1.0]},
                {"SPEAKER_00": [0.0, 1.0], "SPEAKER_01": [1.0, 0.0]},
            ],
            [
                "SPEAKER_00",
                "SPEAKER_01",
                "SPEAKER_02",
                "SPEAKER_03",
                "SPEAKER_03",
                "SPEAKER_02",
            ],
            {"SPEAKER_02": [1.0, 0.0], "SPEAKER_03": [0.0, 1.0]},
        ),
    ],
    ids=["no-embeddings", "all-chunks", "later-chunk-only"],
)
def test_transcribe_renumbers_speakers_only_when_embeddings_link_chunks(
    tmp_path: Path,
    chunk_embeddings: list[dict[str, list[float]] | None],
    expected_labels: list[str],
    expected_embeddings: dict[str, list[float]] | None,
) -> None:
    audio_file = tmp_path / "ep.mp3"
    audio_file.write_bytes(b"audio")
    chunk_dir = tmp_path / "ep.mp3_parts"
    chunk_dir.mkdir()
    chunks = [chunk_dir / f"chunk{i}.mp3" for i in range(len(chunk_embeddings))]
    for chunk in chunks:
        chunk.write_bytes(b"chunk")
    responses: list[dict[str, Any]] = []
    for embeddings in chunk_embeddings:
        response: dict[str, Any] = {
            "segments": [
                {"start": 0.0, "end": 5.0, "text": "a", "speaker": "SPEAKER_00"},
                {"start": 5.0, "end": 10.0, "text": "b", "speaker": "SPEAKER_01"},
            ]
        }
        if embeddings is not None:
            response["speaker_embeddings"] = embeddings
            response["speaker_embedding_model"] = "model"
        responses.append(response)
    transcriber = OpenAIWhisperTranscriber(
        logging.getLogger("test_voiceprints"),
        RemoteWhisperConfig(api_key="test-key", diarize=True, speaker_embeddings=True),
    )
    transcriber.openai_client = MagicMock()
    transcriber.openai_client.audio.transcriptions.create.side_effect = responses

    with patch(
        "podcast_processor.transcribe.split_audio",
        return_value=[(chunk, i * 10_000) for i, chunk in enumerate(chunks)],
    ):
        segments = transcriber.transcribe(str(audio_file))

    assert [seg.speaker_label for seg in segments] == expected_labels
    assert [seg.start for seg in segments] == [0.0, 5.0, 10.0, 15.0, 20.0, 25.0]
    payload = transcriber.last_speaker_embeddings
    assert (payload.embeddings if payload else None) == expected_embeddings


def test_reconcile_chunk_speakers_assigns_best_cosine_first() -> None:
    vec_a = [0.82, math.sqrt(1.0 - 0.82**2), 0.0]
    vec_b = [0.99, math.sqrt(1.0 - 0.99**2), 0.0]
    segments = [
        Segment(start=0.0, end=5.0, text="a", speaker_label="A"),
        Segment(start=5.0, end=10.0, text="b", speaker_label="B"),
    ]
    merged_embeddings = {
        "SPEAKER_00": [1.0, 0.0, 0.0],
        "SPEAKER_01": [0.0, 1.0, 0.0],
    }
    merged_durations = {"SPEAKER_00": 10.0, "SPEAKER_01": 10.0}

    assert cosine_similarity(vec_a, merged_embeddings["SPEAKER_00"]) == pytest.approx(
        0.82
    )
    assert cosine_similarity(vec_b, merged_embeddings["SPEAKER_00"]) == pytest.approx(
        0.99
    )

    next_num = OpenAIWhisperTranscriber._reconcile_chunk_speakers(
        segments,
        {"A": vec_a, "B": vec_b},
        merged_embeddings,
        merged_durations,
        2,
    )

    assert [seg.speaker_label for seg in segments] == ["SPEAKER_02", "SPEAKER_00"]
    assert next_num == 3
    assert merged_embeddings["SPEAKER_02"] == vec_a


# ---------------------------------------------------------------------------
# 2. Canonical space & L2-normalised float32 storage
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "expected_space"),
    [
        (
            "pyannote/speaker-diarization-3.1:speaker-embeddings",
            CANONICAL_WESPEAKER_SPACE,
        ),
        ("pyannote/speaker-diarization-3.1", CANONICAL_WESPEAKER_SPACE),
        (
            "pyannote/speaker-diarization-community-1:speaker-embeddings",
            CANONICAL_WESPEAKER_SPACE,
        ),
        (
            "speakrs/avencera-speakrs-models@a785ebd:wespeaker-resnet34-LM:chunk-cluster-mean",
            CANONICAL_WESPEAKER_SPACE,
        ),
        ("pyannote/wespeaker-voxceleb-resnet34-LM", CANONICAL_WESPEAKER_SPACE),
        (
            "pyannote/wespeaker-voxceleb-resnet34-LM:mean",
            CANONICAL_WESPEAKER_SPACE,
        ),
        ("speechbrain/spkrec-ecapa-voxceleb", "speechbrain/spkrec-ecapa-voxceleb"),
        ("custom-embedder-v2", "custom-embedder-v2"),
    ],
)
def test_canonical_space_mapping(model: str, expected_space: str) -> None:
    assert canonical_space(model) == expected_space


def test_pack_and_unpack_embedding_is_float32_le_l2_normalised() -> None:
    blob, dim = pack_embedding([3.0, 4.0, 0.0])
    assert dim == 3
    assert len(blob) == 12
    assert blob == struct.pack("<3f", 0.6, 0.8, 0.0)
    unpacked = unpack_embedding(blob, dim)
    assert math.isclose(unpacked[0], 0.6, rel_tol=1e-6)
    assert math.isclose(unpacked[1], 0.8, rel_tol=1e-6)
    assert math.isclose(sum(v * v for v in unpacked), 1.0, rel_tol=1e-6)


# ---------------------------------------------------------------------------
# 3. Migration upgrade on a fresh DB (including ON DELETE CASCADE)
# ---------------------------------------------------------------------------


def test_alembic_migration_upgrade_fresh_db_and_cascade(tmp_path: Path) -> None:
    app = _make_test_app(tmp_path)
    db_file = tmp_path / "voiceprints_test.db"

    with app.app_context():
        alembic_upgrade()

    with sqlite3.connect(db_file) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert "speaker_identity" in tables
        assert "speaker_voiceprint" in tables

        vp_cols = {
            row[1]
            for row in conn.execute("PRAGMA table_info(speaker_voiceprint)").fetchall()
        }
        assert {
            "id",
            "post_id",
            "speaker_label",
            "model",
            "space",
            "dim",
            "embedding",
            "clean_seconds",
            "source",
            "identity_id",
            "match_score",
            "match_status",
            "created_at",
        }.issubset(vp_cols)

        # Verify ON DELETE CASCADE from post -> speaker_voiceprint when FK enforcement is enabled.
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(
            "INSERT INTO feed(id, title, rss_url, ad_detection_strategy, enable_profanity_bleeping, confirm_whisperx_endpoint, last_changed_at) "
            "VALUES (1, 'F', 'https://example.com/r.xml', 'llm', 0, 0, '2026-01-01 00:00:00')"
        )
        conn.execute(
            "INSERT INTO post(id, feed_id, guid, download_url, title, whitelisted) "
            "VALUES (10, 1, 'g1', 'https://example.com/a.mp3', 'Ep', 1)"
        )
        blob, dim = pack_embedding([1.0, 0.0, 0.0, 0.0])
        conn.execute(
            "INSERT INTO speaker_voiceprint(post_id, speaker_label, model, space, dim, embedding, source, created_at) "
            "VALUES (10, 'SPEAKER_00', 'm', 'wespeaker-resnet34-lm', ?, ?, 'server', '2026-01-01 00:00:00')",
            (dim, blob),
        )
        conn.execute("DELETE FROM post WHERE id = 10")
        remaining = conn.execute("SELECT COUNT(*) FROM speaker_voiceprint").fetchone()[
            0
        ]
        assert remaining == 0

    # Also verify downgrade cleanly removes the tables.
    with app.app_context():
        alembic_downgrade(revision="e034b58ee2bd")

    with sqlite3.connect(db_file) as conn:
        tables_after = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert "speaker_identity" not in tables_after
        assert "speaker_voiceprint" not in tables_after


# ---------------------------------------------------------------------------
# 4. Pure matching logic (scoring, thresholds, margin, same-post, space)
# ---------------------------------------------------------------------------


def test_score_against_identity_uses_max_of_centroid_and_top3_mean() -> None:
    # Identity has 3 vectors aligned with query and 3 orthogonal outliers:
    # top-3 mean is 1.0, centroid cosine is lower -> max picks top-3 mean.
    query = (1.0, 0.0, 0.0, 0.0)
    vecs = [
        (1.0, 0.0, 0.0, 0.0),
        (1.0, 0.0, 0.0, 0.0),
        (1.0, 0.0, 0.0, 0.0),
        (0.0, 1.0, 0.0, 0.0),
        (0.0, 1.0, 0.0, 0.0),
        (0.0, 1.0, 0.0, 0.0),
    ]
    assert math.isclose(score_against_identity(query, vecs), 1.0, abs_tol=1e-6)

    # Symmetric pair around query: centroid is exact query (cos=1.0),
    # while individual cosines are cos(30deg) ~= 0.866 -> max picks centroid.
    v1 = _unit_2d(math.radians(30))
    v2 = _unit_2d(math.radians(-30))
    assert math.isclose(score_against_identity((1.0, 0.0), [v1, v2]), 1.0, abs_tol=1e-6)
    assert cosine_similarity((1.0, 0.0), v1) < 0.9


def test_rejected_identity_is_excluded_before_candidate_scoring() -> None:
    candidate = MatchCandidate(3, 2, "SPEAKER_00", "model", 2, (1.0, 0.0))
    gallery = [
        GalleryVector(1, 10, "model", 2, (1.0, 0.0)),
        GalleryVector(2, 20, "model", 2, (0.0, 1.0)),
    ]
    assert match_single_voiceprint(candidate, gallery).identity_id == 10
    decision = match_single_voiceprint(candidate, gallery, rejected_identity_ids={10})
    assert decision.identity_id is None
    assert decision.match_status == "unknown"


def test_rejected_suggestion_stays_excluded_on_rematch(tmp_path: Path) -> None:
    app = _make_test_app(tmp_path)
    with app.app_context():
        db.create_all()
        source, target = _seed_feed_and_posts(2)
        alice = SpeakerIdentity(name="Alice")
        db.session.add(alice)
        db.session.flush()
        blob, dim = pack_embedding((1.0, 0.0))
        reference = SpeakerVoiceprint(
            post_id=source.id,
            speaker_label="SPEAKER_00",
            model="model",
            space="model",
            dim=dim,
            embedding=blob,
            source="server",
            identity_id=alice.id,
            match_status="verified",
        )
        suggestion = SpeakerVoiceprint(
            post_id=target.id,
            speaker_label="SPEAKER_00",
            model="model",
            space="model",
            dim=dim,
            embedding=blob,
            source="server",
            identity_id=alice.id,
            match_score=1.0,
            match_status="review",
        )
        db.session.add_all([reference, suggestion])
        db.session.commit()
        from app.writer.actions.voiceprints import reject_voiceprint_suggestion_action

        reject_voiceprint_suggestion_action({"voiceprint_ids": [suggestion.id]})
        db.session.commit()
        assert (
            SpeakerVoiceprintRejection.query.filter_by(
                voiceprint_id=suggestion.id, identity_id=alice.id
            ).count()
            == 1
        )
        with (
            patch.dict("os.environ", {"PODLY_RUST_VOICEPRINT_MATCH_ENABLED": "false"}),
            patch.object(
                voiceprints_module, "_persist_match_decisions", return_value=1
            ) as persist,
        ):
            counts = voiceprints_module.run_matching_for_post(
                target.id, rematch_all=True
            )
        assert counts["unknown"] == 1
        assert persist.call_args.args[0][0].identity_id is None


def _rust_tools_bin() -> Path | None:
    env = os.environ.get("PODLY_RUST_TOOLS_BIN")
    if env and Path(env).exists():
        return Path(env)
    repo_root = Path(__file__).resolve().parents[2]
    for candidate in (
        repo_root / "rust" / "target" / "release" / "podly_tools",
        repo_root / "rust" / "target" / "debug" / "podly_tools",
    ):
        if candidate.exists():
            return candidate
    return None


def test_rust_matcher_decisions_match_python_on_same_database(tmp_path: Path) -> None:
    from shared.rust_sidecar import try_match_voiceprints

    binary = _rust_tools_bin()
    if binary is None:
        pytest.skip("podly_tools binary not built; skipping Rust matcher parity check")

    app = _make_test_app(tmp_path)
    with app.app_context():
        db.create_all()
        posts = _seed_feed_and_posts(4)
        alice = SpeakerIdentity(name="Alice")
        bob = SpeakerIdentity(name="Bob")
        charlie = SpeakerIdentity(name="X")
        db.session.add_all([alice, bob, charlie])
        db.session.flush()
        fixtures: list[
            tuple[
                Post,
                str,
                str,
                str,
                tuple[float, ...],
                int | None,
                str,
                float | None,
            ]
        ] = [
            (posts[0], "A", "model", "model", (1.0, 0.0), alice.id, "verified", None),
            (posts[0], "B", "model", "model", (0.0, 1.0), bob.id, "verified", None),
            (posts[1], "A", "model", "model", (1.0, 0.0), None, "unknown", None),
            (posts[1], "B", "model", "model", (0.79, 0.61), None, "unknown", None),
            (posts[2], "A", "model", "model", (1.0, 0.0), alice.id, "auto", 0.95),
            (posts[3], "A", "m1", "m", (1.0, 0.0, 0.0), charlie.id, "verified", None),
            (posts[3], "B", "m1", "m", (1.0, 0.05, 0.0), charlie.id, "verified", 0.9),
            (posts[3], "A", "m2", "m", (0.7, 0.714, 0.0), None, "unknown", None),
        ]
        for post, label, model, space, vec, identity_id, status, score in fixtures:
            blob, dim = pack_embedding(vec)
            db.session.add(
                SpeakerVoiceprint(
                    post_id=post.id,
                    speaker_label=label,
                    model=model,
                    space=space,
                    dim=dim,
                    embedding=blob,
                    source="server",
                    identity_id=identity_id,
                    match_status=status,
                    match_score=score,
                )
            )
        db.session.flush()
        target = SpeakerVoiceprint.query.filter_by(
            post_id=posts[1].id, speaker_label="A"
        ).one()
        db.session.add(
            SpeakerVoiceprintRejection(voiceprint_id=target.id, identity_id=alice.id)
        )
        db.session.commit()
        rows = SpeakerVoiceprint.query.order_by(
            SpeakerVoiceprint.post_id, SpeakerVoiceprint.id
        ).all()
        rejected = {target.id: {alice.id}}
        modes = [
            (posts[1].id, False, False),
            (posts[3].id, False, False),
            (None, False, False),
            (None, True, False),
            (None, False, True),
        ]
        with patch.dict(
            "os.environ",
            {
                "PODLY_RUST_TOOLS_BIN": str(binary),
                "PODLY_RUST_VOICEPRINT_MATCH_ENABLED": "true",
            },
        ):
            for post_id, rematch_all, only_unassigned in modes:
                rust = try_match_voiceprints(
                    db_path=tmp_path / "voiceprints_test.db",
                    post_id=post_id,
                    rematch_all=rematch_all,
                    only_unassigned=only_unassigned,
                    auto_threshold=0.80,
                    review_threshold=0.60,
                    min_margin=0.10,
                )
                assert rust is not None and rust["engine"] == "rust"
                targets = {
                    row.id
                    for row in rows
                    if (post_id is None or row.post_id == post_id)
                    and (
                        row.match_status != "verified"
                        if rematch_all
                        else row.identity_id is None
                        if only_unassigned and post_id is None
                        else row.match_status not in ("verified", "auto")
                    )
                }
                expected, counts = voiceprints_module._run_matching_for_rows(
                    rows,
                    targets,
                    seed_auto=not rematch_all or post_id is not None,
                    rejected_by_voiceprint=rejected,
                )
                if post_id is None and not rematch_all:
                    preserved = {
                        row.id
                        for row in rows
                        if row.match_status == "review" and row.identity_id is not None
                    }
                    expected = [
                        d
                        for d in expected
                        if d.voiceprint_id not in preserved or d.match_status == "auto"
                    ]
                    counts = {
                        "matched": len(expected),
                        "auto": 0,
                        "review": 0,
                        "unknown": 0,
                    }
                    for decision in expected:
                        counts[decision.match_status] += 1
                assert rust["counts"] == counts
                assert len(rust["decisions"]) == len(expected)
                if post_id == posts[3].id:
                    assert len(expected) == 1
                    assert expected[0].identity_id == charlie.id
                    assert expected[0].match_status == "review"
                for actual, decision in zip(rust["decisions"], expected, strict=True):
                    assert actual["id"] == decision.voiceprint_id
                    assert actual["identity_id"] == decision.identity_id
                    assert actual["match_status"] == decision.match_status
                    assert actual["match_score"] == pytest.approx(decision.match_score)
                    row = next(r for r in rows if r.id == decision.voiceprint_id)
                    name = {
                        alice.id: "Alice",
                        bob.id: "Bob",
                        charlie.id: "X",
                        None: None,
                    }[decision.identity_id]
                    assert (
                        (
                            actual["post_id"],
                            actual["speaker_label"],
                            actual["identity_name"],
                        )
                        == (
                            decision.post_id,
                            decision.speaker_label,
                            decision.identity_name,
                        )
                        == (row.post_id, row.speaker_label, name)
                    )


def test_matching_thresholds_and_margin() -> None:
    gallery = [
        GalleryVector(1, 10, CANONICAL_WESPEAKER_SPACE, 4, (1.0, 0.0, 0.0, 0.0)),
        GalleryVector(2, 20, CANONICAL_WESPEAKER_SPACE, 4, (0.0, 1.0, 0.0, 0.0)),
    ]

    # High score (>=0.80) and large margin (>=0.10) -> auto
    auto_cand = MatchCandidate(
        100, 1, "SPEAKER_00", CANONICAL_WESPEAKER_SPACE, 4, (0.95, 0.31225, 0.0, 0.0)
    )
    auto_dec = match_single_voiceprint(auto_cand, gallery)
    assert auto_dec.identity_id == 10
    assert auto_dec.match_status == "auto"
    assert auto_dec.match_score is not None and auto_dec.match_score >= 0.90

    # High score (>=0.80) but small margin (<0.10) -> review with identity_id = best
    # With id 10 at (1, 0, 0, 0) and id 20 at (0.80, 0.60, 0, 0):
    # query (0.97, 0.2431) scores 0.97 against id 10 and ~0.922 against id 20 (margin ~0.048 < 0.10).
    close_gallery = [
        GalleryVector(1, 10, CANONICAL_WESPEAKER_SPACE, 4, (1.0, 0.0, 0.0, 0.0)),
        GalleryVector(2, 20, CANONICAL_WESPEAKER_SPACE, 4, (0.80, 0.60, 0.0, 0.0)),
    ]
    small_margin_cand = MatchCandidate(
        101,
        1,
        "SPEAKER_01",
        CANONICAL_WESPEAKER_SPACE,
        4,
        (0.97, math.sqrt(1.0 - 0.97**2), 0.0, 0.0),
    )
    margin_dec = match_single_voiceprint(small_margin_cand, close_gallery)
    assert margin_dec.identity_id == 10
    assert margin_dec.match_status == "review"

    # Medium score (0.60..0.80) -> review
    mid_cand = MatchCandidate(
        102, 1, "SPEAKER_02", CANONICAL_WESPEAKER_SPACE, 4, (0.70, 0.0, 0.71414, 0.0)
    )
    mid_dec = match_single_voiceprint(mid_cand, gallery)
    assert mid_dec.identity_id == 10
    assert mid_dec.match_status == "review"

    # Below review threshold (<0.60, e.g. 0.55) -> unknown
    low_cand = MatchCandidate(
        103, 1, "SPEAKER_03", CANONICAL_WESPEAKER_SPACE, 4, (0.55, 0.0, 0.83516, 0.0)
    )
    low_dec = match_single_voiceprint(low_cand, gallery)
    assert low_dec.identity_id is None
    assert low_dec.match_status == "unknown"


def test_matching_space_separation() -> None:
    gallery = [
        GalleryVector(1, 10, CANONICAL_WESPEAKER_SPACE, 4, (1.0, 0.0, 0.0, 0.0)),
    ]
    other_space_cand = MatchCandidate(
        200, 1, "SPEAKER_00", "other/embedder-v1", 4, (1.0, 0.0, 0.0, 0.0)
    )
    dec = match_single_voiceprint(other_space_cand, gallery)
    assert dec.identity_id is None
    assert dec.match_status == "unknown"
    assert dec.match_score is None


def test_matching_same_post_duplicate_rule() -> None:
    gallery = [
        GalleryVector(1, 10, CANONICAL_WESPEAKER_SPACE, 4, (1.0, 0.0, 0.0, 0.0)),
    ]

    def cand(vp_id: int, label: str, score: float) -> MatchCandidate:
        return MatchCandidate(
            vp_id, 1, label, CANONICAL_WESPEAKER_SPACE, 4, _vec_with_cos(score)
        )

    # Two labels above the old 0.85 duplicate threshold: one auto, one review.
    decs = match_post_voiceprints(
        [cand(12, "SPEAKER_00", 0.92), cand(13, "SPEAKER_01", 0.87)], gallery
    )
    assert [(d.identity_id, d.match_status) for d in decs] == [
        (10, "auto"),
        (10, "review"),
    ]

    # Every auto row of the winning label stays auto, whatever its own score.
    decs = match_post_voiceprints(
        [
            cand(12, "SPEAKER_00", 0.95),
            cand(13, "SPEAKER_00", 0.90),
            cand(14, "SPEAKER_01", 0.92),
        ],
        gallery,
    )
    assert [(d.identity_id, d.match_status) for d in decs] == [
        (10, "auto"),
        (10, "auto"),
        (10, "review"),
    ]

    # Equal scores: the lower voiceprint id keeps the identity.
    decs = match_post_voiceprints(
        [cand(21, "SPEAKER_01", 0.9), cand(20, "SPEAKER_00", 0.9)], gallery
    )
    assert [(d.voiceprint_id, d.match_status) for d in decs] == [
        (21, "review"),
        (20, "auto"),
    ]

    # A verified holder in the post leaves every other claim as a suggestion.
    decs = match_post_voiceprints(
        [cand(14, "SPEAKER_01", 0.82), cand(15, "SPEAKER_02", 0.97)],
        gallery,
        existing_verified_in_post={10: {"SPEAKER_00"}},
    )
    assert [(d.identity_id, d.match_status) for d in decs] == [
        (10, "review"),
        (10, "review"),
    ]
    assert decs[1].match_score is not None


def test_match_config_reads_env_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VOICEPRINT_AUTO_THRESHOLD", "0.70")
    monkeypatch.setenv("VOICEPRINT_REVIEW_THRESHOLD", "0.50")
    monkeypatch.setenv("VOICEPRINT_MIN_MARGIN", "0.15")

    cfg = VoiceprintMatchConfig.from_env()
    assert cfg.auto_threshold == 0.70
    assert cfg.review_threshold == 0.50
    assert cfg.min_margin == 0.15


# ---------------------------------------------------------------------------
# 5. TranscriptionManager integration, reprocessing, and failure tolerance
# ---------------------------------------------------------------------------


class _StubTranscriber(Transcriber):
    def __init__(
        self,
        segments: list[Segment],
        payload: SpeakerEmbeddingPayload | None,
    ) -> None:
        self._segments = segments
        self.last_speaker_embeddings = payload

    @property
    def model_name(self) -> str:
        return "whisper-1"

    def transcribe(
        self,
        audio_file_path: str,
        *,
        include_word_timestamps: bool = False,
        progress_callback: Any = None,
    ) -> list[Segment]:
        del audio_file_path, include_word_timestamps, progress_callback
        return list(self._segments)


def _make_runtime_config() -> Config:
    return Config(
        llm_api_key="test-key",
        whisper=RemoteWhisperConfig(
            api_key="test-key", diarize=True, speaker_embeddings=True
        ),
        processing=ProcessingConfig(
            num_segments_to_input_to_prompt=10,
            max_overlap_segments=2,
        ),
        output=OutputConfig(
            fade_ms=1000,
            min_ad_segement_separation_seconds=60,
            min_ad_segment_length_seconds=10,
            min_confidence=0.8,
        ),
    )


def test_transcription_manager_persists_matches_and_replaces_on_reprocess(
    tmp_path: Path,
) -> None:
    app = _make_test_app(tmp_path)
    with app.app_context():
        db.create_all()
        post1, post2 = _seed_feed_and_posts(2)
        post1.unprocessed_audio_path = str(tmp_path / "ep1.mp3")
        post2.unprocessed_audio_path = str(tmp_path / "ep2.mp3")

        # Seed a verified voiceprint for Host Alice on post1
        alice = SpeakerIdentity(name="Host Alice")
        db.session.add(alice)
        db.session.flush()
        blob, dim = pack_embedding([1.0, 0.0, 0.0, 0.0])
        db.session.add(
            SpeakerVoiceprint(
                post_id=post1.id,
                speaker_label="SPEAKER_00",
                model="pyannote/speaker-diarization-3.1:speaker-embeddings",
                space=CANONICAL_WESPEAKER_SPACE,
                dim=dim,
                embedding=blob,
                source="backfill",
                identity_id=alice.id,
                match_status="verified",
            )
        )
        db.session.commit()

        fake_transcriber = _StubTranscriber(
            segments=[
                Segment(start=0.0, end=5.0, text="Hello", speaker_label="SPEAKER_00"),
                Segment(start=5.0, end=10.0, text="World", speaker_label="SPEAKER_01"),
            ],
            payload=SpeakerEmbeddingPayload(
                model="speakrs/avencera-speakrs-models@a785ebd:wespeaker-resnet34-LM:chunk-cluster-mean",
                embeddings={
                    "SPEAKER_00": [0.99, 0.1, 0.0, 0.0],
                    "SPEAKER_01": [0.0, 0.0, 1.0, 0.0],
                },
            ),
        )

        manager = TranscriptionManager(
            logger=logging.getLogger("test_voiceprints"),
            config=_make_runtime_config(),
            transcriber=fake_transcriber,
        )
        segments, _ = manager.transcribe_for_processing(post2)
        assert len(segments) == 2

        vps = (
            SpeakerVoiceprint.query.filter_by(post_id=post2.id)
            .order_by(SpeakerVoiceprint.speaker_label)
            .all()
        )
        assert len(vps) == 2
        assert vps[0].speaker_label == "SPEAKER_00"
        assert vps[0].space == CANONICAL_WESPEAKER_SPACE
        assert vps[0].identity_id == alice.id
        assert vps[0].match_status == "auto"
        assert vps[1].speaker_label == "SPEAKER_01"
        assert vps[1].identity_id is None
        assert vps[1].match_status == "unknown"

        # Reprocessing replaces server voiceprints for post2.
        fake_transcriber.last_speaker_embeddings = SpeakerEmbeddingPayload(
            model="pyannote/speaker-diarization-3.1:speaker-embeddings",
            embeddings={"SPEAKER_NEW": [0.98, 0.1, 0.0, 0.0]},
        )
        manager._persist_and_match_speaker_voiceprints(post2)
        vps_after = SpeakerVoiceprint.query.filter_by(post_id=post2.id).all()
        assert len(vps_after) == 1
        assert vps_after[0].speaker_label == "SPEAKER_NEW"
        assert vps_after[0].identity_id == alice.id
        assert vps_after[0].match_status == "auto"


def test_transcription_manager_does_not_fail_when_voiceprint_saving_raises(
    tmp_path: Path,
) -> None:
    app = _make_test_app(tmp_path)
    with app.app_context():
        db.create_all()
        (post,) = _seed_feed_and_posts(1)
        post.unprocessed_audio_path = str(tmp_path / "ep1.mp3")
        db.session.commit()

        fake_transcriber = _StubTranscriber(
            segments=[
                Segment(
                    start=0.0, end=4.0, text="Test line", speaker_label="SPEAKER_00"
                )
            ],
            payload=SpeakerEmbeddingPayload(
                model="pyannote/speaker-diarization-3.1:speaker-embeddings",
                embeddings={"SPEAKER_00": [1.0, 0.0, 0.0, 0.0]},
            ),
        )

        manager = TranscriptionManager(
            logger=logging.getLogger("test_voiceprints"),
            config=_make_runtime_config(),
            transcriber=fake_transcriber,
        )

        with patch(
            "podcast_processor.transcription_manager.persist_and_match_server_voiceprints",
            side_effect=RuntimeError("boom voiceprint write failed"),
        ):
            segments, _ = manager.transcribe_for_processing(post)

        assert len(segments) == 1
        assert segments[0].text == "Test line"


# ---------------------------------------------------------------------------
# 6. Flask CLI: import / name / match / list
# ---------------------------------------------------------------------------


def test_voiceprints_cli_import_name_match_list(tmp_path: Path) -> None:
    app = _make_test_app(tmp_path)
    with app.app_context():
        db.create_all()
        post1, post2 = _seed_feed_and_posts(2)

        jsonl_path = tmp_path / "backfill.jsonl"
        lines = [
            json.dumps(
                {
                    "post_id": post1.id,
                    "speaker_label": "SPEAKER_00",
                    "model": "pyannote/speaker-diarization-3.1:speaker-embeddings",
                    "embedding": [2.0, 0.0, 0.0, 0.0],
                    "clean_seconds": 45.2,
                    "identity": "Host Alice",
                    "status": "verified",
                }
            ),
            json.dumps(
                {
                    "post_guid": post2.guid,
                    "speaker_label": "SPEAKER_00",
                    "model": "speakrs/avencera-speakrs-models@a785ebd:wespeaker-resnet34-LM:chunk-cluster-mean",
                    "embedding": [1.95, 0.1, 0.0, 0.0],
                    "clean_seconds": 30.0,
                }
            ),
            json.dumps(
                {
                    "post_id": post2.id,
                    "speaker_label": "SPEAKER_01",
                    "model": "pyannote/speaker-diarization-3.1:speaker-embeddings",
                    "embedding": [0.0, 0.0, 1.0, 0.0],
                }
            ),
        ]
        jsonl_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        runner = app.test_cli_runner()

        # import
        res_import = runner.invoke(args=["voiceprints", "import", str(jsonl_path)])
        assert res_import.exit_code == 0, res_import.output
        import_summary = json.loads(res_import.output)
        assert import_summary["imported"] == 3
        assert import_summary["skipped"] == 0
        assert import_summary["auto"] == 1
        assert import_summary["unknown"] == 1

        vp_post2_s0 = SpeakerVoiceprint.query.filter_by(
            post_id=post2.id, speaker_label="SPEAKER_00"
        ).one()
        assert vp_post2_s0.source == "backfill"
        assert vp_post2_s0.match_status == "auto"
        assert vp_post2_s0.identity is not None
        assert vp_post2_s0.identity.name == "Host Alice"

        # name SPEAKER_01 on post2 -> Host Bob (verified)
        res_name = runner.invoke(
            args=["voiceprints", "name", str(post2.id), "SPEAKER_01", "Host Bob"]
        )
        assert res_name.exit_code == 0, res_name.output
        name_payload = json.loads(res_name.output)
        assert name_payload["identity_name"] == "Host Bob"
        assert name_payload["updated"] == 1

        vp_post2_s1 = SpeakerVoiceprint.query.filter_by(
            post_id=post2.id, speaker_label="SPEAKER_01"
        ).one()
        assert vp_post2_s1.match_status == "verified"
        assert vp_post2_s1.identity is not None
        assert vp_post2_s1.identity.name == "Host Bob"

        # match --all preserves verified rows and rematches auto
        res_match = runner.invoke(args=["voiceprints", "match", "--all"])
        assert res_match.exit_code == 0, res_match.output
        match_summary = json.loads(res_match.output)
        assert match_summary["auto"] == 1

        # list --identity "Host Alice"
        res_list = runner.invoke(
            args=["voiceprints", "list", "--identity", "Host Alice"]
        )
        assert res_list.exit_code == 0, res_list.output
        assert "Host Alice" in res_list.output
        assert "Host Bob" not in res_list.output


def test_voiceprints_cli_import_backfills_removed_ad_windows_without_overwriting(
    tmp_path: Path,
) -> None:
    from app.routes.voices_routes import _removed_windows_for_post

    app = _make_test_app(tmp_path)
    with app.app_context():
        db.create_all()
        post1, post2 = _seed_feed_and_posts(2)
        post2.removed_ad_windows = [[5.0, 10.0]]
        post2.cut_stats_source = "recorded"
        db.session.commit()

        jsonl_path = tmp_path / "backfill_windows.jsonl"
        lines = [
            json.dumps(
                {
                    "post_id": post1.id,
                    "speaker_label": "SPEAKER_00",
                    "model": "pyannote/speaker-diarization-3.1:speaker-embeddings",
                    "embedding": [1.0, 0.0, 0.0, 0.0],
                    "removed_ad_windows": [[12.5, 48.0], [120.0, 155.25]],
                }
            ),
            json.dumps(
                {
                    "post_id": post2.id,
                    "speaker_label": "SPEAKER_00",
                    "model": "pyannote/speaker-diarization-3.1:speaker-embeddings",
                    "embedding": [0.0, 1.0, 0.0, 0.0],
                    "removed_ad_windows": [[99.0, 110.0]],
                }
            ),
        ]
        jsonl_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        runner = app.test_cli_runner()
        res = runner.invoke(args=["voiceprints", "import", str(jsonl_path)])
        assert res.exit_code == 0, res.output
        summary = json.loads(res.output)
        assert summary["imported"] == 2
        assert summary["removed_ad_windows_backfilled"] == 1

        db.session.expire_all()
        p1 = db.session.get(Post, post1.id)
        p2 = db.session.get(Post, post2.id)
        assert p1 is not None and p2 is not None
        assert p1.removed_ad_windows == [[12.5, 48.0], [120.0, 155.25]]
        assert p1.cut_stats_source == "backfill"
        # Works immediately in voices_routes even when original_duration_seconds is None.
        assert _removed_windows_for_post(p1, []) == [(12.5, 48.0), (120.0, 155.25)]
        # Existing stored windows on post2 were NOT overwritten.
        assert p2.removed_ad_windows == [[5.0, 10.0]]
        assert p2.cut_stats_source == "recorded"


def test_voiceprints_cli_import_accepts_review_status_and_excludes_from_centroids(
    tmp_path: Path,
) -> None:
    from app.routes.voices_routes import voices_bp

    app = _make_test_app(tmp_path)
    app.register_blueprint(voices_bp)
    with app.app_context():
        db.create_all()
        post1, post2 = _seed_feed_and_posts(2)

        jsonl_path = tmp_path / "review_import.jsonl"
        lines = [
            json.dumps(
                {
                    "post_id": post1.id,
                    "speaker_label": "SPEAKER_00",
                    "model": "pyannote/speaker-diarization-3.1:speaker-embeddings",
                    "embedding": [1.0, 0.0, 0.0, 0.0],
                    "identity": "Derek Thompson",
                    "status": "review",
                }
            ),
            json.dumps(
                {
                    "post_id": post2.id,
                    "speaker_label": "SPEAKER_00",
                    "model": "pyannote/speaker-diarization-3.1:speaker-embeddings",
                    "embedding": [1.0, 0.0, 0.0, 0.0],
                }
            ),
        ]
        jsonl_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        runner = app.test_cli_runner()
        res = runner.invoke(args=["voiceprints", "import", str(jsonl_path)])
        assert res.exit_code == 0, res.output
        summary = json.loads(res.output)
        assert summary["imported"] == 2
        assert summary["skipped"] == 0

        db.session.expire_all()
        vp1 = SpeakerVoiceprint.query.filter_by(
            post_id=post1.id, speaker_label="SPEAKER_00"
        ).one()
        vp2 = SpeakerVoiceprint.query.filter_by(
            post_id=post2.id, speaker_label="SPEAKER_00"
        ).one()

        # Imported 'review' suggestion must be preserved and appear in the review queue.
        assert vp1.match_status == "review"
        assert vp1.identity is not None
        assert vp1.identity.name == "Derek Thompson"

        # 'review' rows must NOT be used for centroids, so post2 stays unknown.
        assert vp2.match_status == "unknown"
        assert vp2.identity_id is None

        client = app.test_client()
        queue_resp = client.get("/api/voices/review-queue")
        assert queue_resp.status_code == 200
        review_cards = queue_resp.get_json()["review_cards"]
        assert len(review_cards) == 1
        assert review_cards[0]["suggested_identity_name"] == "Derek Thompson"


# ---------------------------------------------------------------------------
# 7. Stats API includes speaker identity & status (Python + Rust parity)
# ---------------------------------------------------------------------------


def test_post_stats_includes_speaker_identity_and_status(tmp_path: Path) -> None:
    app = _make_test_app(tmp_path)
    with app.app_context():
        db.create_all()
        (post,) = _seed_feed_and_posts(1)
        db.session.add_all(
            [
                TranscriptSegment(
                    post_id=post.id,
                    sequence_num=0,
                    start_time=0.0,
                    end_time=10.0,
                    text="Welcome back!",
                    speaker_label="SPEAKER_00",
                ),
                TranscriptSegment(
                    post_id=post.id,
                    sequence_num=1,
                    start_time=10.0,
                    end_time=15.0,
                    text="Thanks for having me.",
                    speaker_label="SPEAKER_01",
                ),
            ]
        )
        alice = SpeakerIdentity(name="Host Alice")
        db.session.add(alice)
        db.session.flush()
        blob, dim = pack_embedding([1.0, 0.0, 0.0, 0.0])
        db.session.add(
            SpeakerVoiceprint(
                post_id=post.id,
                speaker_label="SPEAKER_00",
                model="pyannote/speaker-diarization-3.1:speaker-embeddings",
                space=CANONICAL_WESPEAKER_SPACE,
                dim=dim,
                embedding=blob,
                source="server",
                identity_id=alice.id,
                match_score=0.92,
                match_status="auto",
            )
        )
        db.session.commit()

        client = app.test_client()
        with patch("app.routes.post_routes.try_render_post_stats", return_value=None):
            resp = client.get(f"/api/posts/{post.guid}/stats")

        assert resp.status_code == 200
        payload = resp.get_json()
        assert payload is not None

        assert payload["processing_stats"]["speaker_breakdown"] == [
            {
                "speaker_label": "SPEAKER_00",
                "speaking_time_seconds": 10.0,
                "speaking_percentage": 66.7,
                "segment_count": 1,
                "speaker_identity": "Host Alice",
                "speaker_identity_status": "auto",
            },
            {
                "speaker_label": "SPEAKER_01",
                "speaking_time_seconds": 5.0,
                "speaking_percentage": 33.3,
                "segment_count": 1,
            },
        ]
        assert payload["transcript_segments"][0]["speaker_identity"] == "Host Alice"
        assert payload["transcript_segments"][0]["speaker_identity_status"] == "auto"
        assert "speaker_identity" not in payload["transcript_segments"][1]

        # When the Rust sidecar binary is built (e.g., under scripts/ci.sh),
        # verify the Rust stats path returns identical speaker identity fields.
        from shared import rust_sidecar

        if os.environ.get("PODLY_RUST_TOOLS_BIN"):
            log_path = tmp_path / "app.log"
            log_path.write_text("", encoding="utf-8")
            with patch.dict(os.environ, {"PODLY_RUST_STATS_ENABLED": "true"}):
                rust_payload = rust_sidecar.try_render_post_stats(
                    db_path=tmp_path / "voiceprints_test.db",
                    post_guid=post.guid,
                    min_confidence=0.8,
                    min_ad_segment_separation_seconds=60.0,
                    min_ad_segment_length_seconds=10.0,
                    enable_boundary_refinement=False,
                    stats_debug=False,
                    log_path=log_path,
                    in_root=tmp_path / "in",
                    srv_root=tmp_path / "srv",
                )
            assert isinstance(rust_payload, dict), (
                "Rust stats render fell back to Python"
            )
            assert (
                rust_payload["processing_stats"]["speaker_breakdown"]
                == payload["processing_stats"]["speaker_breakdown"]
            )
            assert (
                rust_payload["transcript_segments"][0]["speaker_identity"]
                == "Host Alice"
            )
            assert (
                rust_payload["transcript_segments"][0]["speaker_identity_status"]
                == "auto"
            )
            assert "speaker_identity" not in rust_payload["transcript_segments"][1]


def test_stored_auto_claim_is_not_overtaken_by_a_new_match() -> None:
    gallery = [
        GalleryVector(1, 10, CANONICAL_WESPEAKER_SPACE, 4, (1.0, 0.0, 0.0, 0.0)),
    ]
    candidate = MatchCandidate(
        20, 1, "SPEAKER_01", CANONICAL_WESPEAKER_SPACE, 4, _vec_with_cos(0.83)
    )
    decisions = match_post_voiceprints(
        [candidate], gallery, existing_auto_in_post={10: [("SPEAKER_00", 0.81)]}
    )
    # The stored SPEAKER_00 match is never demoted by this update, so
    # SPEAKER_01 can only be a suggestion.
    assert decisions[0].identity_id == 10
    assert decisions[0].match_status == "review"


def test_writer_rejects_stale_backfill_and_rejected_match(tmp_path: Path) -> None:
    import base64

    from app.writer.actions.voiceprints import (
        update_voiceprint_matches_action,
        upsert_voiceprints_backfill_action,
    )
    from podcast_processor.voiceprint_backfill import labeled_transcript_fingerprint

    app = _make_test_app(tmp_path)
    with app.app_context():
        db.create_all()
        (post,) = _seed_feed_and_posts(1)
        db.session.add_all(
            [
                TranscriptSegment(
                    post_id=post.id,
                    sequence_num=i,
                    start_time=i * 1.25,
                    end_time=i * 1.25 + 1.0,
                    text="x",
                    speaker_label=f"SPEAKER_0{i}",
                )
                for i in range(2)
            ]
        )
        db.session.commit()
        fingerprint = labeled_transcript_fingerprint(TranscriptSegment.query.all())
        # Same ids and labels, but a line timed differently: a reprocessed transcript.
        stale = [list(line) for line in fingerprint]
        stale[1][4] += 500
        blob, dim = pack_embedding((1.0, 0.0))
        item = {
            "post_id": post.id,
            "speaker_label": "SPEAKER_00",
            "model": "m",
            "space": "s",
            "dim": dim,
            "embedding_b64": base64.b64encode(blob).decode(),
        }

        def call(lines: list[list[Any]]) -> dict[str, Any]:
            return upsert_voiceprints_backfill_action(
                {
                    "items": [item],
                    "require_unchanged": {"post_id": post.id, "segments": lines},
                }
            )

        assert call(stale) == {"upserted": 0, "skipped": "changed"}
        assert call(fingerprint) == {"upserted": 1}
        assert call(fingerprint) == {"upserted": 0, "skipped": "changed"}

        vp = SpeakerVoiceprint.query.one()
        identity = SpeakerIdentity(name="Rejected")
        other = SpeakerIdentity(name="Other")
        db.session.add_all([identity, other])
        db.session.flush()
        db.session.add(
            SpeakerVoiceprintRejection(voiceprint_id=vp.id, identity_id=identity.id)
        )
        db.session.commit()

        def update(identity_id: int) -> dict[str, Any]:
            return update_voiceprint_matches_action(
                {
                    "updates": [
                        {
                            "id": vp.id,
                            "identity_id": identity_id,
                            "match_score": 0.9,
                            "match_status": "auto",
                        }
                    ]
                }
            )

        assert update(identity.id) == {"updated": 0}
        assert update(other.id) == {"updated": 1}


@pytest.mark.parametrize("rust", [False, True], ids=["python", "rust"])
def test_matcher_result_is_dropped_when_its_rows_changed(
    tmp_path: Path, rust: bool
) -> None:
    from app.writer.actions.voiceprints import update_voiceprint_matches_action
    from app.writer.client import writer_client

    binary = _rust_tools_bin()
    if rust and binary is None:
        pytest.skip("podly_tools binary not built; skipping Rust matcher check")

    app = _make_test_app(tmp_path)
    with app.app_context():
        db.create_all()
        named, first, second = _seed_feed_and_posts(3)
        alice = SpeakerIdentity(name="Alice")
        db.session.add(alice)
        db.session.flush()
        alice_id = alice.id
        blob, dim = pack_embedding((1.0, 0.0))
        for post, identity_id, status in (
            (named, alice_id, "verified"),
            (first, None, None),
            (second, None, None),
        ):
            db.session.add(
                SpeakerVoiceprint(
                    post_id=post.id,
                    speaker_label="SPEAKER_00",
                    model="m",
                    space="s",
                    dim=dim,
                    embedding=blob,
                    source="server",
                    identity_id=identity_id,
                    match_status=status,
                )
            )
        db.session.commit()
        first_id, second_id = first.id, second.id
        sent: list[dict[str, Any]] = []

        def relabel_then_write(
            _name: str, params: dict[str, Any], wait: bool = True
        ) -> SimpleNamespace:
            sent.extend(params["updates"])
            row = SpeakerVoiceprint.query.filter_by(post_id=first_id).one()
            row.speaker_label = "SPEAKER_07"
            db.session.commit()
            data = update_voiceprint_matches_action(params)
            db.session.commit()
            return SimpleNamespace(success=True, data=data)

        env = {"PODLY_RUST_VOICEPRINT_MATCH_ENABLED": "true" if rust else "false"}
        if binary is not None:
            env["PODLY_RUST_TOOLS_BIN"] = str(binary)
        with (
            patch.dict("os.environ", env),
            patch.object(writer_client, "action", relabel_then_write),
        ):
            counts = voiceprints_module.run_matching_all()

        assert counts["auto"] == 2
        assert counts["updated"] == 1
        assert [
            (
                update["expected_post_id"],
                update["expected_speaker_label"],
                update["expected_identity_name"],
            )
            for update in sent
        ] == [(first_id, "SPEAKER_00", "Alice"), (second_id, "SPEAKER_00", "Alice")]
        assert (
            SpeakerVoiceprint.query.filter_by(post_id=first_id).one().identity_id
            is None
        )
        assert (
            SpeakerVoiceprint.query.filter_by(post_id=second_id).one().identity_id
            == alice_id
        )


def test_rust_grouping_matches_python_on_same_database(tmp_path: Path) -> None:
    from app.routes.voices_routes import _load_unknown_inputs, _unknown_cluster_nodes
    from podcast_processor.voiceprints import group_unknown_voiceprints
    from shared.rust_sidecar import try_group_unknown_voiceprints

    binary = _rust_tools_bin()
    if binary is None:
        pytest.skip("podly_tools binary not built; skipping Rust grouping parity check")

    app = _make_test_app(tmp_path)
    with app.app_context():
        db.create_all()
        posts = _seed_feed_and_posts(3)
        fixtures = [
            (posts[0], "A", "s", (1.0, 0.0, 0.0), None),
            (posts[1], "A", "s", (0.95, 0.31, 0.0), "unknown"),
            (posts[2], "B", "s", (0.0, 1.0, 0.0), None),
            (posts[2], "A", "other", (1.0, 0.0, 0.0), "unknown"),
            (posts[1], "C", "s", (0.0, 0.0, 1.0), "review"),
        ]
        for post, label, space, vec, status in fixtures:
            blob, dim = pack_embedding(vec)
            db.session.add(
                SpeakerVoiceprint(
                    post_id=post.id,
                    speaker_label=label,
                    model=space,
                    space=space,
                    dim=dim,
                    embedding=blob,
                    source="server",
                    match_status=status,
                )
            )
        db.session.commit()
        expected = [
            (g.group_number, g.space, list(g.voiceprint_ids), list(g.post_ids))
            for g in group_unknown_voiceprints(
                _unknown_cluster_nodes(_load_unknown_inputs()), threshold=0.8
            )
        ]
        with patch.dict(
            "os.environ",
            {
                "PODLY_RUST_TOOLS_BIN": str(binary),
                "PODLY_RUST_VOICEPRINT_GROUP_ENABLED": "true",
            },
        ):
            rust = try_group_unknown_voiceprints(
                db_path=tmp_path / "voiceprints_test.db", threshold=0.8
            )
    assert rust is not None
    assert [
        (g["group_number"], g["space"], g["voiceprint_ids"], g["post_ids"])
        for g in rust
    ] == expected
    assert len(expected) == 3


def _node(
    vp_id: int, post_id: int, vector: tuple[float, ...], space: str = "s"
) -> UnknownClusterNode:
    return UnknownClusterNode(
        voiceprint_id=vp_id,
        post_id=post_id,
        speaker_label=f"SPEAKER_{vp_id}",
        space=space,
        dim=len(vector),
        vector=vector,
    )


def _group_ids(groups: list[Any]) -> list[tuple[int, ...]]:
    return sorted(g.voiceprint_ids for g in groups)


def _two_hosts_with_bridge() -> list[UnknownClusterNode]:
    """Manny voices around angle 0, Noah around 60 degrees, one bridging pair."""
    manny = [_unit_2d(math.radians(a)) for a in (0, 2, -2)]
    noah = [_unit_2d(math.radians(a)) for a in (60, 62, 58)]
    nodes = [_node(1 + i, 1 + i, v) for i, v in enumerate(manny)]
    nodes += [_node(11 + i, 1 + i, v) for i, v in enumerate(noah)]
    # Bridge: one Noah-labelled voice that is close to Manny (cos ~0.9 to 1).
    nodes.append(_node(20, 4, _unit_2d(math.radians(25))))
    return nodes


def test_grouping_keeps_two_co_occurring_hosts_apart() -> None:
    nodes = _two_hosts_with_bridge()
    groups = group_unknown_voiceprints(nodes, 0.80, 0.75)
    manny_group = next(g for g in groups if 1 in g.voiceprint_ids)
    noah_group = next(g for g in groups if 11 in g.voiceprint_ids)
    assert manny_group is not noah_group
    assert set(manny_group.voiceprint_ids).isdisjoint(noah_group.voiceprint_ids)


def test_grouping_never_links_two_labels_of_one_post_transitively() -> None:
    # A(post1)-B(post2)-C(post1): A and C are both close to B but share a post.
    nodes = [
        _node(1, 1, _unit_2d(math.radians(0))),
        _node(2, 2, _unit_2d(math.radians(10))),
        _node(3, 1, _unit_2d(math.radians(20))),
    ]
    groups = group_unknown_voiceprints(nodes, 0.80, -1.0)
    for group in groups:
        assert not {1, 3} <= set(group.voiceprint_ids)
    assert _group_ids(groups) == [(1, 2), (3,)]


def test_grouping_centroid_floor_blocks_bridge_between_groups() -> None:
    # Two tight pairs from different posts, 70 degrees apart, joined by one
    # 0.9 pair: single link would merge them, the centroid floor must not.
    angle = math.radians
    nodes = [
        _node(1, 1, _unit_2d(angle(0))),
        _node(2, 2, _unit_2d(angle(1))),
        _node(3, 3, _unit_2d(angle(27))),
        _node(4, 4, _unit_2d(angle(28))),
        _node(5, 5, _unit_2d(angle(55))),
    ]
    assert _group_ids(group_unknown_voiceprints(nodes, 0.80, -1.0)) == [(1, 2, 3, 4, 5)]
    blocked = group_unknown_voiceprints(nodes, 0.80, 0.95)
    assert len(blocked) > 1


def test_grouping_merges_strongest_pairs_first_and_ignores_input_order() -> None:
    nodes = [
        *_two_hosts_with_bridge(),
        _node(30, 5, (1.0, 0.0)),
        _node(31, 6, (1.0, 0.0)),
        _node(32, 7, (1.0, 0.0)),
    ]
    expected = [
        (g.group_number, g.voiceprint_ids, g.post_ids)
        for g in group_unknown_voiceprints(nodes, 0.80, 0.75)
    ]
    for seed in range(5):
        shuffled = list(nodes)
        random.Random(seed).shuffle(shuffled)
        assert [
            (g.group_number, g.voiceprint_ids, g.post_ids)
            for g in group_unknown_voiceprints(shuffled, 0.80, 0.75)
        ] == expected
    # Equal-cosine ties resolve by ascending ids: 30 joins 31 before 32.
    tie_nodes = [
        _node(30, 5, (1.0, 0.0)),
        _node(31, 6, (1.0, 0.0)),
        _node(32, 6, (1.0, 0.0)),
    ]
    assert _group_ids(group_unknown_voiceprints(tie_nodes, 0.80, 0.75)) == [
        (30, 31),
        (32,),
    ]


def test_centroid_floor_env_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VOICEPRINT_UNKNOWN_GROUP_CENTROID_FLOOR", raising=False)
    assert default_unknown_group_centroid_floor() == 0.75
    monkeypatch.setenv("VOICEPRINT_UNKNOWN_GROUP_CENTROID_FLOOR", "0.9")
    assert default_unknown_group_centroid_floor() == 0.9


def _add_voiceprint(
    post: Post,
    label: str,
    vec: tuple[float, ...],
    identity_id: int | None = None,
    status: str | None = "unknown",
    score: float | None = None,
    space: str = "s",
) -> None:
    blob, dim = pack_embedding(vec)
    db.session.add(
        SpeakerVoiceprint(
            post_id=post.id,
            speaker_label=label,
            model=space,
            space=space,
            dim=dim,
            embedding=blob,
            source="server",
            identity_id=identity_id,
            match_status=status,
            match_score=score,
        )
    )


def test_rust_grouping_guards_match_python_on_same_database(tmp_path: Path) -> None:
    from app.routes.voices_routes import _load_unknown_inputs, _unknown_cluster_nodes
    from shared.rust_sidecar import try_group_unknown_voiceprints

    binary = _rust_tools_bin()
    if binary is None:
        pytest.skip("podly_tools binary not built; skipping Rust grouping parity check")

    app = _make_test_app(tmp_path)
    with app.app_context():
        db.create_all()
        posts = _seed_feed_and_posts(6)
        nodes = _two_hosts_with_bridge()
        for node in nodes:
            _add_voiceprint(posts[node.post_id - 1], node.speaker_label, node.vector)
        _add_voiceprint(posts[5], "H", (0.0, 1.0), status="held")
        db.session.commit()
        cluster = _unknown_cluster_nodes(_load_unknown_inputs())
        with patch.dict(
            "os.environ",
            {
                "PODLY_RUST_TOOLS_BIN": str(binary),
                "PODLY_RUST_VOICEPRINT_GROUP_ENABLED": "true",
            },
        ):
            for floor in (0.75, 0.99, -1.0):
                expected = [
                    (g.group_number, g.space, list(g.voiceprint_ids), list(g.post_ids))
                    for g in group_unknown_voiceprints(cluster, 0.8, floor)
                ]
                rust = try_group_unknown_voiceprints(
                    db_path=tmp_path / "voiceprints_test.db",
                    threshold=0.8,
                    centroid_floor=floor,
                )
                assert rust is not None
                assert [
                    (g["group_number"], g["space"], g["voiceprint_ids"], g["post_ids"])
                    for g in rust
                ] == expected
        assert len(cluster) == len(nodes)


def test_matching_leaves_held_rows_alone_and_never_uses_them(tmp_path: Path) -> None:
    app = _make_test_app(tmp_path)
    with app.app_context():
        db.create_all()
        posts = _seed_feed_and_posts(2)
        alice = SpeakerIdentity(name="Alice")
        db.session.add(alice)
        db.session.flush()
        _add_voiceprint(posts[0], "A", (1.0, 0.0), alice.id, "verified")
        _add_voiceprint(posts[1], "H", (1.0, 0.0), alice.id, "held", 0.99)
        db.session.commit()
        rows = SpeakerVoiceprint.query.order_by(SpeakerVoiceprint.id).all()
        held = rows[1]
        for rematch_all in (False, True):
            targets = {
                int(r.id)
                for r in rows
                if r.match_status != "verified"
                and (rematch_all or r.match_status != "auto")
            }
            decisions, _ = voiceprints_module._run_matching_for_rows(
                rows, targets, seed_auto=not rematch_all
            )
            assert all(d.voiceprint_id != held.id for d in decisions)
        # A held row is not a gallery example either.
        _add_voiceprint(posts[1], "B", (1.0, 0.0), None, "unknown")
        db.session.commit()
        rows = SpeakerVoiceprint.query.order_by(SpeakerVoiceprint.id).all()
        decisions, _ = voiceprints_module._run_matching_for_rows(
            rows, {int(rows[2].id)}, seed_auto=True
        )
        assert [(d.identity_id, d.match_status) for d in decisions] == [
            (alice.id, "auto")
        ]
        gallery_ids = {
            int(r.id) for r in rows if r.match_status in ("verified", "auto")
        }
        assert int(held.id) not in gallery_ids


def test_rust_matcher_same_post_and_held_rules_match_python(tmp_path: Path) -> None:
    from shared.rust_sidecar import try_match_voiceprints

    binary = _rust_tools_bin()
    if binary is None:
        pytest.skip("podly_tools binary not built; skipping Rust matcher parity check")

    app = _make_test_app(tmp_path)
    with app.app_context():
        db.create_all()
        posts = _seed_feed_and_posts(4)
        alice = SpeakerIdentity(name="Alice")
        bob = SpeakerIdentity(name="Bob")
        db.session.add_all([alice, bob])
        db.session.flush()
        _add_voiceprint(posts[0], "G", (1.0, 0.0, 0.0), alice.id, "verified")
        _add_voiceprint(posts[0], "V", (0.0, 1.0, 0.0), bob.id, "verified")
        # Two labels above 0.85 for Alice in one post.
        _add_voiceprint(posts[1], "A", _vec_with_cos(0.92, 3))
        _add_voiceprint(posts[1], "B", _vec_with_cos(0.97, 3))
        # Equal scores: tie goes to the lower voiceprint id.
        _add_voiceprint(posts[2], "A", _vec_with_cos(0.9, 3))
        _add_voiceprint(posts[2], "B", _vec_with_cos(0.9, 3))
        # Verified Alice already in this post, plus a stored auto Bob.
        _add_voiceprint(posts[3], "V", (1.0, 0.0, 0.0), alice.id, "verified")
        _add_voiceprint(posts[3], "A", _vec_with_cos(0.99, 3))
        _add_voiceprint(posts[3], "H", (1.0, 0.0, 0.0), alice.id, "held", 0.9)
        db.session.commit()
        rows = SpeakerVoiceprint.query.order_by(
            SpeakerVoiceprint.post_id, SpeakerVoiceprint.id
        ).all()
        by_key = {(r.post_id, r.speaker_label): r for r in rows}
        with patch.dict(
            "os.environ",
            {
                "PODLY_RUST_TOOLS_BIN": str(binary),
                "PODLY_RUST_VOICEPRINT_MATCH_ENABLED": "true",
            },
        ):
            for rematch_all in (False, True):
                rust = try_match_voiceprints(
                    db_path=tmp_path / "voiceprints_test.db",
                    post_id=None,
                    rematch_all=rematch_all,
                    only_unassigned=False,
                    auto_threshold=0.80,
                    review_threshold=0.60,
                    min_margin=0.10,
                )
                assert rust is not None and rust["engine"] == "rust"
                targets = {
                    int(r.id)
                    for r in rows
                    if r.match_status not in ("verified", "held")
                    and (rematch_all or r.match_status != "auto")
                }
                expected, _ = voiceprints_module._run_matching_for_rows(
                    rows, targets, seed_auto=not rematch_all
                )
                assert sorted(
                    (
                        d["id"],
                        d["identity_id"],
                        d["match_status"],
                        d["match_score"],
                    )
                    for d in rust["decisions"]
                ) == sorted(
                    (d.voiceprint_id, d.identity_id, d.match_status, d.match_score)
                    for d in expected
                )
                by_id = {d["id"]: d for d in rust["decisions"]}
                assert by_key[(posts[3].id, "H")].id not in by_id
                p2 = [by_id[by_key[(posts[1].id, lbl)].id] for lbl in "AB"]
                assert [d["match_status"] for d in p2] == ["review", "auto"]
                p3 = [by_id[by_key[(posts[2].id, lbl)].id] for lbl in "AB"]
                assert [d["match_status"] for d in p3] == ["auto", "review"]
                assert by_id[by_key[(posts[3].id, "A")].id]["match_status"] == "review"


def test_diarize_with_embeddings_parses_route_and_falls_back_on_404(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import requests

    audio = tmp_path / "episode.mp3"
    audio.write_bytes(b"audio")
    seen: list[dict[str, Any]] = []

    class FakeResponse:
        def __init__(self, status: int, body: dict[str, Any] | None = None) -> None:
            self.status_code = status
            self._body = body or {}

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise requests.HTTPError(str(self.status_code))

        def json(self) -> dict[str, Any]:
            return self._body

    responses = [
        FakeResponse(
            200,
            {
                "duration": 30.0,
                "diarization": [
                    {"start": 0.0, "end": 12.0, "speaker": "SPEAKER_00"},
                    {"start": 12.0, "end": 30.0, "speaker": "SPEAKER_01"},
                ],
                "speaker_embeddings": {
                    "SPEAKER_00": [1.0, 0.0],
                    "SPEAKER_01": [0.0, float("nan")],
                },
                "speaker_embedding_model": "speakrs/model",
            },
        ),
        FakeResponse(404),
    ]

    def fake_post(url, headers, files, timeout):
        seen.append({"url": url, "auth": headers["Authorization"], "timeout": timeout})
        return responses.pop(0)

    monkeypatch.setattr(requests, "post", fake_post)
    transcriber = OpenAIWhisperTranscriber(
        logging.getLogger("test"),
        RemoteWhisperConfig(api_key="secret", base_url="http://parakeet:7474/v1/"),
    )

    result = transcriber.diarize_with_embeddings(str(audio))
    assert result is not None
    turns, payload = result
    assert [(t.start, t.end, t.speaker_label) for t in turns] == [
        (0.0, 12.0, "SPEAKER_00"),
        (12.0, 30.0, "SPEAKER_01"),
    ]
    assert payload is not None
    assert payload.embeddings == {"SPEAKER_00": [1.0, 0.0]}
    assert seen[0] == {
        "url": "http://parakeet:7474/v1/audio/diarization",
        "auth": "Bearer secret",
        "timeout": 1800,
    }

    assert transcriber.diarize_with_embeddings(str(audio)) is None


def test_transcription_requests_embeddings_per_feed_from_the_global_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from podcast_processor.voiceprints import feed_voiceprints_enabled

    assert feed_voiceprints_enabled(SimpleNamespace(voiceprints_enabled=None), True)
    assert not feed_voiceprints_enabled(
        SimpleNamespace(voiceprints_enabled=False), True
    )
    assert feed_voiceprints_enabled(SimpleNamespace(voiceprints_enabled=True), False)

    base = RemoteWhisperConfig(
        api_key="k", base_url="http://remote.invalid", diarize=True
    )
    transcriber = OpenAIWhisperTranscriber(logging.getLogger("test"), base)
    manager = TranscriptionManager(
        logging.getLogger("test"),
        _make_runtime_config(),
        model_call_query=MagicMock(),
        segment_query=MagicMock(),
        db_session=MagicMock(),
        transcriber=transcriber,
    )
    allowed = Post(
        id=1,
        feed=Feed(title="A", rss_url="https://a.invalid/rss", voiceprints_enabled=True),
    )
    inherit = Post(id=2, feed=Feed(title="I", rss_url="https://i.invalid/rss"))

    manager._apply_feed_voiceprint_setting(allowed)
    assert transcriber.config.speaker_embeddings is True
    # The next show starts from the configured default, not the last show's value.
    manager._apply_feed_voiceprint_setting(inherit)
    assert transcriber.config.speaker_embeddings is False

    saved: list[int] = []
    monkeypatch.setattr(
        "podcast_processor.transcription_manager.persist_and_match_server_voiceprints",
        lambda post_id, **_: saved.append(post_id),
    )
    transcriber.last_speaker_embeddings = SpeakerEmbeddingPayload(
        model="m", embeddings={"SPEAKER_00": [1.0, 0.0]}
    )
    manager._persist_and_match_speaker_voiceprints(inherit)
    manager._persist_and_match_speaker_voiceprints(allowed)
    assert saved == [1]


def test_delete_feed_voiceprints_removes_only_that_show(tmp_path: Path) -> None:
    from app.writer.actions.voiceprints import delete_feed_voiceprints_action

    app = _make_test_app(tmp_path)
    with app.app_context():
        db.create_all()
        kept_feed = Feed(title="Kept", rss_url="https://example.com/kept.xml")
        db.session.add(kept_feed)
        db.session.flush()
        (purged_post,) = _seed_feed_and_posts(1)
        kept_post = Post(
            feed_id=kept_feed.id,
            guid="kept-guid",
            download_url="https://example.com/kept.mp3",
            title="Kept",
        )
        db.session.add(kept_post)
        identity = SpeakerIdentity(name="Someone")
        db.session.add(identity)
        db.session.flush()
        blob, dim = pack_embedding((1.0, 0.0))
        rows = [
            SpeakerVoiceprint(
                post_id=post.id,
                speaker_label="SPEAKER_00",
                model="m",
                space="s",
                dim=dim,
                embedding=blob,
                source="backfill",
            )
            for post in (purged_post, kept_post)
        ]
        db.session.add_all(rows)
        db.session.flush()
        db.session.add(
            SpeakerVoiceprintRejection(
                voiceprint_id=rows[0].id, identity_id=identity.id
            )
        )
        db.session.commit()

        result = delete_feed_voiceprints_action({"feed_id": purged_post.feed_id})
        db.session.commit()

        assert result == {"deleted": 1}
        assert [vp.post_id for vp in SpeakerVoiceprint.query.all()] == [kept_post.id]
        assert SpeakerVoiceprintRejection.query.count() == 0


def test_writer_skips_backfill_when_the_show_setting_changed(tmp_path: Path) -> None:
    import base64

    from app.writer.actions.voiceprints import upsert_voiceprints_backfill_action
    from podcast_processor.voiceprint_backfill import labeled_transcript_fingerprint

    app = _make_test_app(tmp_path)
    with app.app_context():
        db.create_all()
        (post,) = _seed_feed_and_posts(1)
        post.feed.voiceprints_enabled = False
        db.session.add(
            TranscriptSegment(
                post_id=post.id,
                sequence_num=0,
                start_time=0.0,
                end_time=1.25,
                text="x",
                speaker_label="SPEAKER_00",
            )
        )
        db.session.commit()
        blob, dim = pack_embedding((1.0, 0.0))
        params = {
            "items": [
                {
                    "post_id": post.id,
                    "speaker_label": "SPEAKER_00",
                    "model": "m",
                    "space": "s",
                    "dim": dim,
                    "embedding_b64": base64.b64encode(blob).decode(),
                }
            ],
            "require_unchanged": {
                "post_id": post.id,
                "segments": labeled_transcript_fingerprint(
                    TranscriptSegment.query.all()
                ),
                # Backfill started while the show was switched on.
                "feed_voiceprints_enabled": True,
            },
        }

        assert upsert_voiceprints_backfill_action(params) == {
            "upserted": 0,
            "skipped": "changed",
        }
        params["require_unchanged"]["feed_voiceprints_enabled"] = False
        assert upsert_voiceprints_backfill_action(params) == {"upserted": 1}


def test_diarize_with_embeddings_falls_back_when_the_upload_is_too_large(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import requests

    audio = tmp_path / "long.mp3"
    audio.write_bytes(b"audio")

    class TooLarge:
        status_code = 413

        def raise_for_status(self) -> None:
            raise AssertionError("413 must fall back, not raise")

    monkeypatch.setattr(requests, "post", lambda *a, **k: TooLarge())
    transcriber = OpenAIWhisperTranscriber(
        logging.getLogger("test"),
        RemoteWhisperConfig(api_key="k", base_url="http://parakeet:7474/v1"),
    )
    assert transcriber.diarize_with_embeddings(str(audio)) is None


def test_word_timestamp_recovery_honours_the_show_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = RemoteWhisperConfig(
        api_key="k",
        base_url="http://remote.invalid",
        diarize=True,
        speaker_embeddings=True,
    )
    transcriber = OpenAIWhisperTranscriber(logging.getLogger("test"), base)
    seen: list[bool] = []

    def fake_transcribe(path, **_kwargs):
        seen.append(transcriber.config.speaker_embeddings)
        return []

    monkeypatch.setattr(transcriber, "transcribe", fake_transcribe)
    manager = TranscriptionManager(
        logging.getLogger("test"),
        _make_runtime_config(),
        model_call_query=MagicMock(),
        segment_query=MagicMock(),
        db_session=MagicMock(),
        transcriber=transcriber,
    )
    monkeypatch.setattr(manager, "get_reusable_transcription", lambda post: [])
    monkeypatch.setattr(manager, "_persist_transcript_word_timestamps", lambda *a: None)
    post = Post(
        id=5,
        unprocessed_audio_path="/tmp/ep.mp3",
        feed=Feed(
            title="Off", rss_url="https://off.invalid/rss", voiceprints_enabled=False
        ),
    )

    manager.transcribe_for_processing(post, include_word_timestamps=True)

    # The global setting is on, but this show is off: the recovery request
    # must not ask for embeddings.
    assert seen == [False]


@pytest.mark.parametrize("rust", [False, True], ids=["python", "rust"])
def test_matcher_result_is_dropped_when_a_reprocess_reuses_the_row_id(
    tmp_path: Path, rust: bool
) -> None:
    import base64

    from app.writer.actions.voiceprints import (
        replace_server_voiceprints_action,
        update_voiceprint_matches_action,
    )
    from app.writer.client import writer_client

    binary = _rust_tools_bin()
    if rust and binary is None:
        pytest.skip("podly_tools binary not built; skipping Rust matcher check")

    app = _make_test_app(tmp_path)
    with app.app_context():
        db.create_all()
        named, target = _seed_feed_and_posts(2)
        alice = SpeakerIdentity(name="Alice")
        db.session.add(alice)
        db.session.flush()
        blob, dim = pack_embedding((1.0, 0.0))
        for post, identity_id, status in (
            (named, alice.id, "verified"),
            (target, None, None),
        ):
            db.session.add(
                SpeakerVoiceprint(
                    post_id=post.id,
                    speaker_label="SPEAKER_00",
                    model="m",
                    space="s",
                    dim=dim,
                    embedding=blob,
                    source="server",
                    identity_id=identity_id,
                    match_status=status,
                )
            )
        db.session.commit()
        target_id = target.id
        old_id = SpeakerVoiceprint.query.filter_by(post_id=target_id).one().id
        reprocess = True

        def reprocess_then_write(
            _name: str, params: dict[str, Any], wait: bool = True
        ) -> SimpleNamespace:
            if reprocess:
                other, other_dim = pack_embedding((0.0, 1.0))
                replace_server_voiceprints_action(
                    {
                        "post_id": target_id,
                        "model": "m",
                        "space": "s",
                        "voiceprints": [
                            {
                                "speaker_label": "SPEAKER_00",
                                "dim": other_dim,
                                "embedding_b64": base64.b64encode(other).decode(),
                            }
                        ],
                    }
                )
                db.session.commit()
            data = update_voiceprint_matches_action(params)
            db.session.commit()
            return SimpleNamespace(success=True, data=data)

        env = {"PODLY_RUST_VOICEPRINT_MATCH_ENABLED": "true" if rust else "false"}
        if binary is not None:
            env["PODLY_RUST_TOOLS_BIN"] = str(binary)
        with (
            patch.dict("os.environ", env),
            patch.object(writer_client, "action", reprocess_then_write),
        ):
            counts = voiceprints_module.run_matching_all()
            assert (counts["auto"], counts["updated"]) == (1, 0)
            row = SpeakerVoiceprint.query.filter_by(post_id=target_id).one()
            assert (row.id, row.identity_id) == (old_id, None)

            reprocess = False
            assert voiceprints_module.run_matching_all()["updated"] == 1


def test_voiceprints_cli_import_skips_a_guid_shared_by_several_feeds(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    app = _make_test_app(tmp_path)
    with app.app_context():
        db.create_all()
        (post,) = _seed_feed_and_posts(1)
        other_feed = Feed(title="Other", rss_url="https://example.com/other.xml")
        db.session.add(other_feed)
        db.session.flush()
        db.session.add(
            Post(
                feed_id=other_feed.id,
                guid=post.guid,
                download_url="https://example.com/other.mp3",
                title="Same guid",
            )
        )
        db.session.commit()
        record = {
            "speaker_label": "SPEAKER_00",
            "model": "m",
            "embedding": [1.0, 0.0],
        }
        jsonl_path = tmp_path / "shared.jsonl"
        jsonl_path.write_text(
            json.dumps({**record, "post_guid": post.guid})
            + "\n"
            + json.dumps({**record, "post_id": post.id})
            + "\n",
            encoding="utf-8",
        )

        with caplog.at_level("WARNING", logger="global_logger"):
            summary = import_voiceprints_jsonl(jsonl_path)

        assert (summary["imported"], summary["skipped"]) == (1, 1)
        assert "Skipping line 1" in caplog.text
        assert "use post_id" in caplog.text
        assert [vp.post_id for vp in SpeakerVoiceprint.query.all()] == [post.id]
