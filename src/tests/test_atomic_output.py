"""Tests for atomic output staging and chapter-write failure cleanup."""

import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.models import Post, ProcessingJob
from podcast_processor.chapter_reader import Chapter
from podcast_processor.chapter_writer import ChapterWriteError
from podcast_processor.podcast_processor import PodcastProcessor


def test_atomic_output_publishes_only_after_success(tmp_path: Path) -> None:
    final = tmp_path / "episode.m4a"
    with PodcastProcessor._atomic_output(str(final)) as staging:
        assert staging.endswith(".partial.m4a")
        Path(staging).write_bytes(b"complete")
        assert not final.exists()
    assert final.read_bytes() == b"complete"
    assert not list(tmp_path.glob("*.partial.*"))


def test_atomic_output_discards_failed_chapter_write(tmp_path: Path) -> None:
    final = tmp_path / "episode.m4a"
    with pytest.raises(RuntimeError, match="chapters"):
        with PodcastProcessor._atomic_output(str(final)) as staging:
            Path(staging).write_bytes(b"no chapters")
            raise RuntimeError("chapters failed")
    assert not final.exists()
    assert not list(tmp_path.glob("*.partial.*"))


def test_atomic_output_clears_stale_partial_before_build(tmp_path: Path) -> None:
    final = tmp_path / "episode.mp3"
    stale = tmp_path / "episode.partial.mp3"
    stale.write_bytes(b"leftover from a previous crash")

    with PodcastProcessor._atomic_output(str(final)) as staging:
        assert not stale.exists()
        Path(staging).write_bytes(b"fresh")

    assert final.read_bytes() == b"fresh"


def test_write_chapters_or_discard_removes_output_and_clears_db_on_error(
    tmp_path: Path,
) -> None:
    processor = object.__new__(PodcastProcessor)
    processor.logger = MagicMock()

    output = tmp_path / "episode.m4a"
    output.write_bytes(b"chapterless audio")
    post = Post(
        id=42,
        feed_id=1,
        guid="guid-42",
        title="Episode",
        download_url="https://example.com/episode.mp3",
        processed_audio_path=str(output),
    )

    with (
        patch(
            "podcast_processor.podcast_processor.write_adjusted_chapters",
            side_effect=ChapterWriteError("boom"),
        ),
        patch("podcast_processor.podcast_processor.writer_client") as mock_writer,
    ):
        mock_writer.update.return_value = SimpleNamespace(success=True)
        with pytest.raises(ChapterWriteError, match="boom"):
            processor._write_chapters_or_discard(
                post=post,
                processed_audio_path=str(output),
                chapters_to_keep=[Chapter("c0", "Intro", 0, 1000)],
                removed_segments=[],
            )

    assert not output.exists()
    assert post.processed_audio_path is None
    mock_writer.update.assert_called_once_with(
        "Post", 42, {"processed_audio_path": None}, wait=True
    )


def test_chapter_based_processing_discards_partial_on_chapter_failure(
    tmp_path: Path,
) -> None:
    processor = object.__new__(PodcastProcessor)
    processor.logger = logging.getLogger("test_atomic_output")
    processor.status_manager = MagicMock()
    processor._finalize_processing = MagicMock()

    source = tmp_path / "source.m4a"
    source.write_bytes(b"source audio")
    final = tmp_path / "final.m4a"

    post = Post(
        id=1,
        feed_id=1,
        guid="guid-1",
        title="Episode",
        download_url="https://example.com/episode.mp3",
        unprocessed_audio_path=str(source),
    )
    job = ProcessingJob(id="job-1", post_guid="guid-1", status="running")
    kept = [Chapter("c0", "Intro", 0, 1000)]

    with (
        patch(
            "podcast_processor.podcast_processor.ChapterAdDetector.detect",
            return_value=([], kept, []),
        ),
        patch(
            "podcast_processor.podcast_processor.write_adjusted_chapters",
            side_effect=ChapterWriteError("cannot embed"),
        ),
    ):
        with pytest.raises(ChapterWriteError, match="cannot embed"):
            processor._perform_chapter_based_processing(
                post,
                job,
                str(final),
            )

    assert not final.exists()
    assert not list(tmp_path.glob("*.partial.*"))
    processor._finalize_processing.assert_not_called()
