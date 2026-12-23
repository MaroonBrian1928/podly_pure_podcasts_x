from unittest.mock import MagicMock

from app.extensions import db
from app.models import Feed, Post
from podcast_processor.ad_classifier import AdClassifier
from podcast_processor.audio_processor import AudioProcessor
from podcast_processor.podcast_downloader import PodcastDownloader
from podcast_processor.podcast_processor import PodcastProcessor
from podcast_processor.processing_status_manager import ProcessingStatusManager
from podcast_processor.transcription_manager import TranscriptionManager
from shared.test_utils import create_standard_test_config


def test_remove_unprocessed_audio_deletes_file(app, tmp_path) -> None:
    file_path = tmp_path / "raw.mp3"
    file_path.write_text("audio")

    with app.app_context():
        # Create a real Post object
        feed = Feed(
            title="Test Feed",
            description="Test Description",
            author="Test Author",
            rss_url="https://example.com/feed.xml",
        )
        db.session.add(feed)
        db.session.commit()

        post = Post(
            guid="test-guid",
            title="Test Episode",
            download_url="https://example.com/episode.mp3",
            feed_id=feed.id,
            unprocessed_audio_path=str(file_path),
        )
        db.session.add(post)
        db.session.commit()

        processor = PodcastProcessor(
            config=create_standard_test_config(),
            transcription_manager=MagicMock(spec=TranscriptionManager),
            ad_classifier=MagicMock(spec=AdClassifier),
            audio_processor=MagicMock(spec=AudioProcessor),
            status_manager=MagicMock(spec=ProcessingStatusManager),
            db_session=db.session,
            downloader=MagicMock(spec=PodcastDownloader),
        )

        processor._remove_unprocessed_audio(post)

        assert post.unprocessed_audio_path is None
        assert not file_path.exists()


def test_remove_unprocessed_audio_keeps_file_when_retention_positive(
    app, tmp_path
) -> None:
    file_path = tmp_path / "raw-kept.mp3"
    file_path.write_text("audio")

    with app.app_context():
        feed = Feed(
            title="Test Feed",
            description="Test Description",
            author="Test Author",
            rss_url="https://example.com/feed-keep.xml",
        )
        db.session.add(feed)
        db.session.commit()

        post = Post(
            guid="test-keep-guid",
            title="Test Episode Keep",
            download_url="https://example.com/episode-keep.mp3",
            feed_id=feed.id,
            unprocessed_audio_path=str(file_path),
        )
        db.session.add(post)
        db.session.commit()

        cfg = create_standard_test_config()
        cfg.original_audio_retention_days = 7

        processor = PodcastProcessor(
            config=cfg,
            transcription_manager=MagicMock(spec=TranscriptionManager),
            ad_classifier=MagicMock(spec=AdClassifier),
            audio_processor=MagicMock(spec=AudioProcessor),
            status_manager=MagicMock(spec=ProcessingStatusManager),
            db_session=db.session,
            downloader=MagicMock(spec=PodcastDownloader),
        )

        processor._remove_unprocessed_audio(post)

        assert post.unprocessed_audio_path == str(file_path)
        assert file_path.exists()


def test_finalize_preserves_unprocessed_path_when_retention_positive(
    app, tmp_path, monkeypatch
) -> None:
    from types import SimpleNamespace

    from app.models import ProcessingJob
    from podcast_processor import podcast_processor as pp_module

    unprocessed = tmp_path / "orig.mp3"
    unprocessed.write_text("orig-audio")
    processed = tmp_path / "proc.mp3"
    processed.write_text("proc-audio")

    with app.app_context():
        feed = Feed(
            title="Finalize Feed",
            description="desc",
            author="author",
            rss_url="https://example.com/finalize-feed.xml",
        )
        db.session.add(feed)
        db.session.commit()

        post = Post(
            guid="finalize-keep-guid",
            title="Finalize Keep",
            download_url="https://example.com/finalize.mp3",
            feed_id=feed.id,
            unprocessed_audio_path=str(unprocessed),
        )
        db.session.add(post)
        db.session.commit()

        cfg = create_standard_test_config()
        cfg.original_audio_retention_days = 3

        processor = PodcastProcessor(
            config=cfg,
            transcription_manager=MagicMock(spec=TranscriptionManager),
            ad_classifier=MagicMock(spec=AdClassifier),
            audio_processor=MagicMock(spec=AudioProcessor),
            status_manager=MagicMock(spec=ProcessingStatusManager),
            db_session=db.session,
            downloader=MagicMock(spec=PodcastDownloader),
        )

        updates: list[dict] = []

        def fake_update(model_name, record_id, data, wait=True):
            updates.append(dict(data))
            return SimpleNamespace(success=True)

        monkeypatch.setattr(pp_module.writer_client, "update", fake_update)
        monkeypatch.setattr(pp_module, "get_audio_duration_ms", lambda _p: 120_000)

        processor._finalize_processing(
            post,
            ProcessingJob(total_steps=4),
            str(processed),
        )

        assert unprocessed.exists()
        assert len(updates) == 1
        assert updates[0]["unprocessed_audio_path"] == str(unprocessed)
        assert updates[0]["processed_audio_path"] == str(processed)


def test_download_step_reuses_kept_original_without_downloading(app, tmp_path) -> None:
    from app.models import ProcessingJob

    kept_original = tmp_path / "kept-original.mp3"
    kept_original.write_bytes(b"original-bytes")

    with app.app_context():
        feed = Feed(
            title="Reuse Feed",
            description="desc",
            author="author",
            rss_url="https://example.com/reuse-feed.xml",
        )
        db.session.add(feed)
        db.session.commit()

        post = Post(
            guid="reuse-guid",
            title="Reuse Episode",
            download_url="https://example.com/reuse.mp3",
            feed_id=feed.id,
            unprocessed_audio_path=str(kept_original),
        )
        db.session.add(post)
        db.session.commit()

        downloader = MagicMock(spec=PodcastDownloader)
        processor = PodcastProcessor(
            config=create_standard_test_config(),
            transcription_manager=MagicMock(spec=TranscriptionManager),
            ad_classifier=MagicMock(spec=AdClassifier),
            audio_processor=MagicMock(spec=AudioProcessor),
            status_manager=MagicMock(spec=ProcessingStatusManager),
            db_session=db.session,
            downloader=downloader,
        )

        processor._handle_download_step(
            post,
            ProcessingJob(id="reprocess-job", post_guid=post.guid, status="running"),
            post.guid,
            post.title,
            "reprocess-job",
        )

        downloader.download_episode.assert_not_called()
        assert post.unprocessed_audio_path == str(kept_original)
