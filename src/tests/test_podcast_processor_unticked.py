import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

from flask import Flask

from app.extensions import db
from app.models import Feed, Post, ProcessingJob
from podcast_processor.ad_classifier import AdClassifier
from podcast_processor.audio_processor import AudioProcessor
from podcast_processor.podcast_downloader import PodcastDownloader
from podcast_processor.podcast_processor import PodcastProcessor
from podcast_processor.processing_status_manager import ProcessingStatusManager
from podcast_processor.transcription_manager import TranscriptionManager
from shared.test_utils import create_standard_test_config


def test_process_skips_job_when_post_unticked_after_queueing(app) -> None:
    """A post unticked after its job was dequeued ends 'skipped', not 'failed'."""
    with app.app_context():
        feed = Feed(title="Test Feed", rss_url="https://example.com/feed.xml")
        db.session.add(feed)
        db.session.commit()
        post = Post(
            guid="unticked-guid",
            title="Unticked Episode",
            download_url="https://example.com/episode.mp3",
            feed_id=feed.id,
            whitelisted=False,
        )
        db.session.add(post)
        db.session.add(
            ProcessingJob(
                id="job-unticked", post_guid="unticked-guid", status="pending"
            )
        )
        db.session.commit()

        status_manager = MagicMock(spec=ProcessingStatusManager)
        downloader = MagicMock(spec=PodcastDownloader)
        processor = PodcastProcessor(
            config=create_standard_test_config(),
            transcription_manager=MagicMock(spec=TranscriptionManager),
            ad_classifier=MagicMock(spec=AdClassifier),
            audio_processor=MagicMock(spec=AudioProcessor),
            status_manager=status_manager,
            db_session=db.session,
            downloader=downloader,
        )
        processor._notify_processing_failed = MagicMock()  # type: ignore[method-assign]

        assert processor.process(post, job_id="job-unticked") is None

        statuses = [
            call.args[1] for call in status_manager.update_job_status.call_args_list
        ]
        assert statuses == ["skipped"]
        skipped_call = status_manager.update_job_status.call_args_list[-1]
        assert skipped_call.args[2] == 4
        assert skipped_call.args[4] == 100.0
        processor._notify_processing_failed.assert_not_called()
        downloader.download_episode.assert_not_called()


def test_process_skips_job_when_post_unticked_after_loading(tmp_path: Path) -> None:
    """The worker loads the post first; an untick after that must still count."""
    db_path = tmp_path / "unticked.sqlite"
    app = Flask(__name__)
    app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{db_path}"
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    db.init_app(app)
    with app.app_context():
        db.create_all()
        feed = Feed(title="Test Feed", rss_url="https://example.com/feed.xml")
        db.session.add(feed)
        db.session.flush()
        db.session.add_all(
            [
                Post(
                    guid="unticked-late",
                    title="Unticked Episode",
                    download_url="https://example.com/episode.mp3",
                    feed_id=feed.id,
                    whitelisted=True,
                ),
                ProcessingJob(
                    id="job-unticked-late", post_guid="unticked-late", status="pending"
                ),
            ]
        )
        db.session.commit()

        post = Post.query.filter_by(guid="unticked-late").one()
        assert post.whitelisted is True
        with sqlite3.connect(db_path) as connection:
            connection.execute("UPDATE post SET whitelisted = 0")
        connection.close()

        status_manager = MagicMock(spec=ProcessingStatusManager)
        downloader = MagicMock(spec=PodcastDownloader)
        downloader.download_episode.return_value = None
        processor = PodcastProcessor(
            config=create_standard_test_config(),
            transcription_manager=MagicMock(spec=TranscriptionManager),
            ad_classifier=MagicMock(spec=AdClassifier),
            audio_processor=MagicMock(spec=AudioProcessor),
            status_manager=status_manager,
            db_session=db.session,
            downloader=downloader,
        )

        assert processor.process(post, job_id="job-unticked-late") is None

        assert [
            call.args[1] for call in status_manager.update_job_status.call_args_list
        ] == ["skipped"]
        downloader.download_episode.assert_not_called()
        db.session.remove()
        db.engine.dispose()
