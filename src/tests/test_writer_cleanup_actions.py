from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.extensions import db
from app.models import (
    AudioSegment,
    Feed,
    Identification,
    ModelCall,
    Post,
    ProcessingJob,
    SpeakerIdentity,
    SpeakerVoiceprint,
    SpeakerVoiceprintRejection,
    TranscriptSegment,
)
from app.writer.actions.cleanup import (
    cleanup_original_audio_only_action,
    clear_post_processing_data_action,
    clear_post_processing_data_keep_transcript_action,
)


def test_clear_post_processing_data_action_clears_chapter_data(app) -> None:
    with app.app_context():
        feed = Feed(
            title="Test Feed",
            description="Test Description",
            author="Test Author",
            rss_url="https://example.com/feed.xml",
        )
        db.session.add(feed)
        db.session.commit()

        post = Post(
            guid="cleanup-test-guid",
            title="Cleanup Test Episode",
            download_url="https://example.com/episode.mp3",
            feed_id=feed.id,
            unprocessed_audio_path="/tmp/in.mp3",
            processed_audio_path="/tmp/out.mp3",
            duration=123,
            removed_ad_windows=[[1.0, 2.0]],
            original_duration_seconds=300.0,
            cut_stats_source="recorded",
            chapter_data='{"chapter_source":"transcript","chapters_for_output":[]}',
            transcript_word_timestamps=[
                {
                    "sequence_num": 0,
                    "words": [{"word": "hello", "start": 0.0, "end": 0.5}],
                }
            ],
        )
        db.session.add(post)
        db.session.commit()
        db.session.add(
            AudioSegment(
                post_id=post.id,
                start_time=0.0,
                end_time=2.0,
                label="music",
            )
        )
        db.session.commit()

        result = clear_post_processing_data_action({"post_id": post.id})
        db.session.commit()
        db.session.refresh(post)

        assert result == {"post_id": post.id}
        assert post.unprocessed_audio_path is None
        assert post.processed_audio_path is None
        assert post.duration is None
        assert post.removed_ad_windows is None
        assert post.original_duration_seconds is None
        assert post.cut_stats_source is None
        assert post.chapter_data is None
        assert post.transcript_word_timestamps is None
        assert AudioSegment.query.filter_by(post_id=post.id).count() == 0


def test_clear_post_processing_data_keep_transcript_preserves_transcript(app) -> None:
    with app.app_context():
        feed = Feed(
            title="Test Feed",
            description="Test Description",
            author="Test Author",
            rss_url="https://example.com/feed.xml",
        )
        db.session.add(feed)
        db.session.commit()

        post = Post(
            guid="cleanup-keep-transcript-guid",
            title="Cleanup Keep Transcript Episode",
            download_url="https://example.com/episode.mp3",
            feed_id=feed.id,
            unprocessed_audio_path="/tmp/in.mp3",
            processed_audio_path="/tmp/out.mp3",
            duration=321,
            removed_ad_windows=[[1.0, 2.0]],
            original_duration_seconds=300.0,
            cut_stats_source="recorded",
            chapter_data='{"chapter_source":"transcript","chapters_for_output":[]}',
            bleep_windows=[{"start_time": 1.25, "end_time": 1.75}],
            transcript_word_timestamps=[
                {
                    "sequence_num": 0,
                    "words": [{"word": "hello", "start": 0.0, "end": 0.5}],
                }
            ],
            refined_ad_boundaries=[{"start": 1.0, "end": 2.0}],
            refined_ad_boundaries_updated_at=datetime.now(UTC).replace(tzinfo=None),
        )
        db.session.add(post)
        db.session.commit()
        db.session.add(
            AudioSegment(
                post_id=post.id,
                start_time=2.0,
                end_time=4.0,
                label="noise",
            )
        )
        db.session.commit()

        seg = TranscriptSegment(
            post_id=post.id,
            sequence_num=0,
            start_time=0.0,
            end_time=5.0,
            text="hello",
        )
        db.session.add(seg)
        identity = SpeakerIdentity(name="Verified Host")
        voiceprint = SpeakerVoiceprint(
            post_id=post.id,
            speaker_label="SPEAKER_00",
            model="test",
            space="test",
            dim=1,
            embedding=b"\x00\x00\x80?",
            source="server",
            match_status="verified",
            identity=identity,
        )
        db.session.add_all([identity, voiceprint])
        db.session.flush()
        db.session.add(
            SpeakerVoiceprintRejection(
                voiceprint_id=voiceprint.id,
                identity_id=identity.id,
            )
        )
        db.session.commit()

        whisper_call = ModelCall(
            post_id=post.id,
            first_segment_sequence_num=0,
            last_segment_sequence_num=0,
            model_name="groq_whisper-large-v3-turbo",
            prompt="Whisper transcription job",
            status="success",
        )
        local_whisper_call = ModelCall(
            post_id=post.id,
            first_segment_sequence_num=0,
            last_segment_sequence_num=0,
            model_name="local_base.en",
            prompt="Whisper transcription job",
            status="success",
        )
        llm_call = ModelCall(
            post_id=post.id,
            first_segment_sequence_num=0,
            last_segment_sequence_num=0,
            model_name="groq/openai/gpt-oss-120b",
            prompt="Classify ads",
            status="success",
        )
        db.session.add(whisper_call)
        db.session.add(local_whisper_call)
        db.session.add(llm_call)
        db.session.commit()

        ident = Identification(
            transcript_segment_id=seg.id,
            model_call_id=llm_call.id,
            label="ad",
            confidence=0.9,
        )
        job = ProcessingJob(post_guid=post.guid, status="completed")
        db.session.add(ident)
        db.session.add(job)
        db.session.commit()

        result = clear_post_processing_data_keep_transcript_action({"post_id": post.id})
        db.session.commit()
        db.session.refresh(post)

        assert result == {"post_id": post.id}
        assert post.unprocessed_audio_path is None
        assert post.processed_audio_path is None
        assert post.duration is None
        assert post.chapter_data is None
        assert post.bleep_windows is None
        assert post.removed_ad_windows is None
        assert post.original_duration_seconds is None
        assert post.cut_stats_source is None
        assert post.transcript_word_timestamps == [
            {
                "sequence_num": 0,
                "words": [{"word": "hello", "start": 0.0, "end": 0.5}],
            }
        ]
        assert post.refined_ad_boundaries is None
        assert post.refined_ad_boundaries_updated_at is None

        assert TranscriptSegment.query.filter_by(post_id=post.id).count() == 1
        assert SpeakerVoiceprint.query.filter_by(post_id=post.id).count() == 1
        assert (
            SpeakerVoiceprintRejection.query.filter_by(
                voiceprint_id=voiceprint.id
            ).count()
            == 1
        )
        assert AudioSegment.query.filter_by(post_id=post.id).count() == 0
        assert (
            ModelCall.query.filter_by(
                post_id=post.id,
                model_name="groq_whisper-large-v3-turbo",
            ).count()
            == 1
        )
        assert (
            ModelCall.query.filter_by(
                post_id=post.id,
                model_name="local_base.en",
            ).count()
            == 1
        )
        assert (
            ModelCall.query.filter_by(
                post_id=post.id,
                model_name="groq/openai/gpt-oss-120b",
            ).count()
            == 0
        )
        assert Identification.query.count() == 0
        assert ProcessingJob.query.filter_by(post_guid=post.guid).count() == 0


def test_prepare_post_for_auto_retry_clears_cut_stats(app) -> None:
    from app.writer.actions.cleanup import prepare_post_for_auto_retry_action

    with app.app_context():
        feed = Feed(
            title="Test Feed",
            description="d",
            author="a",
            rss_url="https://example.com/retry.xml",
        )
        db.session.add(feed)
        db.session.commit()
        post = Post(
            guid="cleanup-retry-guid",
            title="Retry Episode",
            download_url="https://example.com/episode.mp3",
            feed_id=feed.id,
            removed_ad_windows=[[1.0, 2.0]],
            original_duration_seconds=300.0,
            cut_stats_source="recorded",
        )
        db.session.add(post)
        db.session.commit()

        prepare_post_for_auto_retry_action({"post_id": post.id})
        db.session.commit()
        db.session.refresh(post)

        assert post.removed_ad_windows is None
        assert post.original_duration_seconds is None
        assert post.cut_stats_source is None


def test_full_cleanup_removes_voiceprints_of_every_source(app) -> None:
    with app.app_context():
        feed = Feed(title="F", rss_url="https://example.com/full-cleanup.xml")
        db.session.add(feed)
        db.session.commit()
        post = Post(
            guid="full-cleanup-voiceprints",
            title="Episode",
            download_url="https://example.com/ep.mp3",
            feed_id=feed.id,
        )
        db.session.add(post)
        db.session.commit()
        identity = SpeakerIdentity(name="Host")
        db.session.add(identity)
        db.session.flush()
        voiceprints = [
            SpeakerVoiceprint(
                post_id=post.id,
                speaker_label="SPEAKER_00",
                model=model,
                space="test",
                dim=1,
                embedding=b"\x00\x00\x80?",
                source=source,
                match_status="verified",
                identity_id=identity.id,
            )
            for model, source in (
                ("server-model", "server"),
                ("backfill-model", "backfill"),
            )
        ]
        db.session.add_all(voiceprints)
        db.session.flush()
        db.session.add(
            SpeakerVoiceprintRejection(
                voiceprint_id=voiceprints[1].id, identity_id=identity.id
            )
        )
        db.session.commit()

        clear_post_processing_data_action({"post_id": post.id})
        db.session.commit()

        assert SpeakerVoiceprint.query.filter_by(post_id=post.id).count() == 0
        assert SpeakerVoiceprintRejection.query.count() == 0


def _post_with_original(path: str) -> Post:
    feed = Feed(title="F", rss_url="https://example.com/original.xml")
    db.session.add(feed)
    db.session.flush()
    post = Post(
        feed_id=feed.id,
        guid="original",
        download_url="https://example.com/original.mp3",
        title="Original",
        unprocessed_audio_path=path,
    )
    db.session.add(post)
    db.session.add(
        ProcessingJob(id="job-original", post_guid="original", status="completed")
    )
    db.session.commit()
    return post


def test_cleanup_original_audio_keeps_the_path_until_the_file_is_deleted(
    app, tmp_path, monkeypatch
) -> None:
    original = tmp_path / "original.mp3"
    original.write_text("orig")
    unlink = Path.unlink

    def denied(self: Path, missing_ok: bool = False) -> None:
        raise PermissionError(13, "Permission denied", str(self))

    with app.app_context():
        post = _post_with_original(str(original))
        monkeypatch.setattr(Path, "unlink", denied)
        with pytest.raises(PermissionError):
            cleanup_original_audio_only_action({"post_id": post.id})
        db.session.rollback()
        assert post.unprocessed_audio_path == str(original)

        monkeypatch.setattr(Path, "unlink", unlink)
        cleanup_original_audio_only_action({"post_id": post.id})
        assert not original.exists()
        assert post.unprocessed_audio_path is None


@pytest.mark.parametrize("gone", ["missing.mp3", "file.txt/original.mp3"])
def test_cleanup_original_audio_clears_the_path_of_a_missing_file(
    app, tmp_path, gone: str
) -> None:
    (tmp_path / "file.txt").write_text("not a directory")
    with app.app_context():
        post = _post_with_original(str(tmp_path / gone))
        cleanup_original_audio_only_action({"post_id": post.id})
        assert post.unprocessed_audio_path is None
