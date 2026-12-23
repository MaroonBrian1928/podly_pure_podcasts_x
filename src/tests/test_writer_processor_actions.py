from __future__ import annotations

import json

import pytest
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import (
    AudioSegment,
    Feed,
    Identification,
    ModelCall,
    Post,
    SpeakerVoiceprint,
    SpeakerVoiceprintRejection,
    TranscriptSegment,
)
from app.writer.actions.processor import (
    _delete_colliding_whisper_model_calls,
    finish_transcription_replace_action,
    finish_transcription_replace_from_artifact_action,
    insert_transcript_segments_action,
    replace_audio_segments_action,
    start_transcription_replace_action,
)


def _create_post() -> Post:
    feed = Feed(title="Writer Processor Feed", rss_url="https://example.com/writer.xml")
    db.session.add(feed)
    db.session.flush()
    post = Post(
        feed_id=feed.id,
        guid="writer-processor-guid",
        download_url="https://example.com/writer.mp3",
        title="Writer Processor Episode",
    )
    db.session.add(post)
    db.session.commit()
    return post


def _create_model_call(post: Post, status: str = "success") -> ModelCall:
    model_call = ModelCall(
        post_id=post.id,
        first_segment_sequence_num=0,
        last_segment_sequence_num=0,
        model_name="test-whisper",
        prompt="Whisper transcription job",
        status=status,
        response="old",
    )
    db.session.add(model_call)
    db.session.commit()
    return model_call


def test_transcription_replace_actions_clear_insert_and_finish(
    app, monkeypatch
) -> None:
    monkeypatch.setenv("PODLY_WRITER_BATCH_SIZE", "1")
    post = _create_post()
    model_call = _create_model_call(post)
    old_segment = TranscriptSegment(
        post_id=post.id,
        sequence_num=0,
        start_time=0.0,
        end_time=1.0,
        text="old",
    )
    db.session.add(old_segment)
    db.session.commit()
    db.session.add(
        Identification(
            transcript_segment_id=old_segment.id,
            model_call_id=model_call.id,
            label="ad",
            confidence=0.9,
        )
    )
    db.session.commit()

    start_result = start_transcription_replace_action(
        {"post_id": post.id, "model_call_id": model_call.id}
    )
    db.session.commit()

    assert start_result == {"post_id": post.id, "deleted_segments": 1}
    assert TranscriptSegment.query.filter_by(post_id=post.id).count() == 0
    assert Identification.query.count() == 0
    db.session.refresh(model_call)
    assert model_call.status == "pending"
    assert model_call.last_segment_sequence_num == -1

    insert_result = insert_transcript_segments_action(
        {
            "post_id": post.id,
            "segments": [
                {"sequence_num": 0, "start_time": 0.0, "end_time": 1.0, "text": "a"},
                {"sequence_num": 1, "start_time": 1.0, "end_time": 2.0, "text": "b"},
            ],
        }
    )
    db.session.commit()

    assert insert_result == {"post_id": post.id, "inserted": 2}
    stored = TranscriptSegment.query.filter_by(post_id=post.id).order_by(
        TranscriptSegment.sequence_num
    )
    assert [segment.text for segment in stored] == ["a", "b"]

    finish_result = finish_transcription_replace_action(
        {
            "post_id": post.id,
            "model_call_id": model_call.id,
            "segment_count": 2,
            "transcript_word_timestamps": [
                {"sequence_num": 0, "words": [{"word": "a", "start": 0, "end": 1}]}
            ],
        }
    )
    db.session.commit()
    db.session.refresh(model_call)
    db.session.refresh(post)

    assert finish_result == {"post_id": post.id, "segment_count": 2}
    assert model_call.status == "success"
    assert model_call.last_segment_sequence_num == 1
    assert post.transcript_word_timestamps == [
        {
            "sequence_num": 0,
            "words": [{"word": "a", "start": 0.0, "end": 1.0, "score": None}],
        }
    ]


def test_retry_start_clears_partial_transcript_rows(app) -> None:
    post = _create_post()
    model_call = _create_model_call(post, status="pending")

    insert_transcript_segments_action(
        {
            "post_id": post.id,
            "segments": [
                {
                    "sequence_num": 0,
                    "start_time": 0.0,
                    "end_time": 1.0,
                    "text": "partial",
                }
            ],
        }
    )
    db.session.commit()

    start_transcription_replace_action(
        {"post_id": post.id, "model_call_id": model_call.id}
    )
    db.session.commit()

    assert TranscriptSegment.query.filter_by(post_id=post.id).count() == 0


def test_start_transcription_replace_clears_only_that_posts_voiceprints(app) -> None:
    post = _create_post()
    other = Post(
        feed_id=post.feed_id,
        guid="other-guid",
        download_url="https://example.com/other.mp3",
        title="Other",
    )
    db.session.add(other)
    db.session.flush()
    rows = [
        SpeakerVoiceprint(
            post_id=post_id,
            speaker_label="SPEAKER_00",
            model=source,
            space="s",
            dim=1,
            embedding=b"\x00\x00\x80\x3f",
            source=source,
        )
        for post_id, source in (
            (post.id, "server"),
            (post.id, "backfill"),
            (other.id, "server"),
        )
    ]
    db.session.add_all(rows)
    db.session.flush()
    db.session.add_all(
        SpeakerVoiceprintRejection(voiceprint_id=row.id, identity_id=7) for row in rows
    )
    db.session.commit()
    kept_id = rows[2].id

    start_transcription_replace_action({"post_id": post.id})
    db.session.commit()

    assert [vp.id for vp in SpeakerVoiceprint.query.all()] == [kept_id]
    assert [r.voiceprint_id for r in SpeakerVoiceprintRejection.query.all()] == [
        kept_id
    ]


def test_finish_transcription_replace_from_artifact_normalizes_and_finishes(
    app, tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("PODLY_INSTANCE_DIR", str(tmp_path / "instance"))
    monkeypatch.setattr(
        "app.writer.actions.processor.normalize_word_timestamps_artifact",
        lambda input_path, output_path: False,
    )
    artifact_dir = tmp_path / "instance" / "data" / "transcript_artifacts"
    artifact_dir.mkdir(parents=True)
    artifact_path = artifact_dir / "words.json"
    artifact_path.write_text(
        json.dumps(
            [
                {
                    "sequence_num": "0",
                    "words": [
                        {"word": "hello", "start": "0.1", "end": "0.4"},
                        {"word": "bad", "start": 1.0, "end": 0.5},
                    ],
                }
            ]
        ),
        encoding="utf-8",
    )

    post = _create_post()
    model_call = _create_model_call(post, status="pending")

    result = finish_transcription_replace_from_artifact_action(
        {
            "post_id": post.id,
            "model_call_id": model_call.id,
            "segment_count": 1,
            "artifact_path": str(artifact_path),
        }
    )
    db.session.commit()
    db.session.refresh(post)
    db.session.refresh(model_call)

    assert result == {"post_id": post.id, "segment_count": 1}
    assert model_call.status == "success"
    assert post.transcript_word_timestamps == [
        {
            "sequence_num": 0,
            "words": [{"word": "hello", "start": 0.1, "end": 0.4, "score": None}],
        }
    ]


def test_replace_audio_segments_batches_and_returns_count(app, monkeypatch) -> None:
    monkeypatch.setenv("PODLY_WRITER_BATCH_SIZE", "1")
    post = _create_post()
    model_call = _create_model_call(post)

    result = replace_audio_segments_action(
        {
            "post_id": post.id,
            "model_call_id": model_call.id,
            "segments": [
                {"label": "speech", "start_time": 0.0, "end_time": 1.0},
                {"label": "music", "start_time": 1.0, "end_time": 2.0},
            ],
        }
    )
    db.session.commit()

    assert result == {"post_id": post.id, "segment_count": 2}
    assert AudioSegment.query.filter_by(post_id=post.id).count() == 2


def test_transcription_replace_drops_conflicting_duplicate_model_calls(app) -> None:
    post = _create_post()
    other_history = ModelCall(
        post_id=post.id,
        first_segment_sequence_num=0,
        last_segment_sequence_num=5,
        model_name="test-whisper",
        prompt="Whisper transcription job",
        status="success",
    )
    placeholder = ModelCall(
        post_id=post.id,
        first_segment_sequence_num=0,
        last_segment_sequence_num=-1,
        model_name="test-whisper",
        prompt="Whisper transcription job",
        status="pending",
    )
    conflicting = ModelCall(
        post_id=post.id,
        first_segment_sequence_num=0,
        last_segment_sequence_num=1,
        model_name="test-whisper",
        prompt="Whisper transcription job",
        status="failed_permanent",
    )
    db.session.add_all([other_history, placeholder, conflicting])
    db.session.flush()
    audio_seg = AudioSegment(
        post_id=post.id,
        model_call_id=conflicting.id,
        label="speech",
        start_time=0.0,
        end_time=1.0,
    )
    db.session.add(audio_seg)
    db.session.commit()

    # Finishing replacement when another row already holds the target (0, 1) range
    # removes only that colliding row, clears any AudioSegment FK pointing to it,
    # and keeps older history rows with other bounds intact.
    finish_transcription_replace_action(
        {
            "post_id": post.id,
            "model_call_id": placeholder.id,
            "segment_count": 2,
        }
    )
    db.session.commit()

    calls = ModelCall.query.filter_by(post_id=post.id).order_by(ModelCall.id).all()
    assert [c.id for c in calls] == [other_history.id, placeholder.id]
    assert calls[1].status == "success"
    assert calls[1].last_segment_sequence_num == 1
    db.session.refresh(audio_seg)
    assert audio_seg.model_call_id is None


def test_finish_transcription_replace_drops_prior_successful_whisper_call(app) -> None:
    post = _create_post()
    other_history = ModelCall(
        post_id=post.id,
        first_segment_sequence_num=0,
        last_segment_sequence_num=5,
        model_name="test-whisper",
        prompt="Whisper transcription job",
        status="success",
    )
    prior_success = ModelCall(
        post_id=post.id,
        first_segment_sequence_num=0,
        last_segment_sequence_num=1,
        model_name="test-whisper",
        prompt="Whisper transcription job",
        status="success",
        response="Prior 2-segment transcript",
    )
    placeholder = ModelCall(
        post_id=post.id,
        first_segment_sequence_num=0,
        last_segment_sequence_num=-1,
        model_name="test-whisper",
        prompt="Whisper transcription job",
        status="pending",
    )
    db.session.add_all([other_history, prior_success, placeholder])
    db.session.flush()
    prior_success_id = prior_success.id
    audio_seg = AudioSegment(
        post_id=post.id,
        model_call_id=prior_success_id,
        label="speech",
        start_time=0.0,
        end_time=1.0,
    )
    db.session.add(audio_seg)
    db.session.commit()

    # Re-transcription produces the same segment count (2 -> range (0, 1)):
    # the earlier successful Whisper row is removed and the new run completes.
    finish_transcription_replace_action(
        {
            "post_id": post.id,
            "model_call_id": placeholder.id,
            "segment_count": 2,
        }
    )
    db.session.commit()

    assert db.session.get(ModelCall, prior_success_id) is None
    calls = ModelCall.query.filter_by(post_id=post.id).order_by(ModelCall.id).all()
    assert [c.id for c in calls] == [other_history.id, placeholder.id]
    assert calls[1].status == "success"
    assert calls[1].last_segment_sequence_num == 1
    db.session.refresh(audio_seg)
    assert audio_seg.model_call_id is None


def test_finish_transcription_replace_does_not_delete_non_whisper_model_call(
    app,
) -> None:
    post = _create_post()
    llm_call = ModelCall(
        post_id=post.id,
        first_segment_sequence_num=0,
        last_segment_sequence_num=1,
        model_name="shared-model",
        prompt="Classify podcast ads",
        status="success",
    )
    whisper_placeholder = ModelCall(
        post_id=post.id,
        first_segment_sequence_num=0,
        last_segment_sequence_num=-1,
        model_name="shared-model",
        prompt="Whisper transcription job",
        status="pending",
    )
    db.session.add_all([llm_call, whisper_placeholder])
    db.session.commit()

    _delete_colliding_whisper_model_calls(
        post_id=post.id,
        model_name="shared-model",
        first_seq=0,
        last_seq=1,
        keep_id=whisper_placeholder.id,
    )
    db.session.flush()
    assert db.session.get(ModelCall, llm_call.id) is not None

    with pytest.raises(IntegrityError):
        finish_transcription_replace_action(
            {
                "post_id": post.id,
                "model_call_id": whisper_placeholder.id,
                "segment_count": 2,
            }
        )
    db.session.rollback()

    assert db.session.get(ModelCall, llm_call.id) is not None
