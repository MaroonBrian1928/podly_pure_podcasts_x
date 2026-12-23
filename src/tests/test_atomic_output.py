"""Tests for atomic output staging and chapter-write failure handling."""

import logging
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from app.models import Feed, Post, ProcessingJob
from podcast_processor.audio_processor import AudioProcessResult
from podcast_processor.chapter_reader import Chapter
from podcast_processor.chapter_writer import ChapterWriteError
from podcast_processor.podcast_processor import PodcastProcessor
from podcast_processor.processing_status_manager import ProcessingStatusManager
from shared.test_utils import create_standard_test_config


def test_atomic_output_publishes_only_after_success(tmp_path: Path) -> None:
    final = tmp_path / "episode.mp3"
    with PodcastProcessor._atomic_output(str(final)) as staging:
        assert staging.endswith(".partial.mp3")
        Path(staging).write_bytes(b"complete")
        assert not final.exists()
    assert final.read_bytes() == b"complete"
    assert not list(tmp_path.glob("*.partial.*"))


def test_atomic_output_discards_failed_chapter_write(tmp_path: Path) -> None:
    final = tmp_path / "episode.mp3"
    with pytest.raises(RuntimeError, match="chapters"):
        with PodcastProcessor._atomic_output(str(final)) as staging:
            Path(staging).write_bytes(b"no chapters")
            raise RuntimeError("chapters failed")
    assert not final.exists()
    assert not list(tmp_path.glob("*.partial.*"))


def test_atomic_output_clears_stale_partial_before_build(tmp_path: Path) -> None:
    final = tmp_path / "episode.mp3"
    with PodcastProcessor._atomic_output(str(final)) as staging:
        stale = Path(staging)
        stale.write_bytes(b"first run")
    stale.write_bytes(b"leftover from a previous crash")

    with PodcastProcessor._atomic_output(str(final)) as staging:
        assert Path(staging) == stale
        assert not stale.exists()
        Path(staging).write_bytes(b"fresh")

    assert final.read_bytes() == b"fresh"


def test_atomic_output_staging_name_is_short_and_unique_per_output(
    tmp_path: Path,
) -> None:
    longest = tmp_path / f"{'t' * 251}.mp3"
    other = tmp_path / f"{'t' * 250}u.mp3"
    with (
        PodcastProcessor._atomic_output(str(longest)) as staging,
        PodcastProcessor._atomic_output(str(other)) as other_staging,
    ):
        assert staging != other_staging
        for path in (Path(staging), Path(other_staging)):
            assert path.parent == tmp_path
            assert re.fullmatch(r"[0-9a-f]{16}\.partial\.mp3", path.name)
            path.write_bytes(path.name.encode())

    assert longest.read_bytes() == Path(staging).name.encode()
    assert other.read_bytes() == Path(other_staging).name.encode()
    assert not list(tmp_path.glob("*.partial.*"))


def test_llm_path_keeps_ad_cut_audio_and_records_warning_on_chapter_failure(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config = create_standard_test_config()
    config.enable_llm_chapter_fallback_tagging = True
    config.enable_word_level_boundary_refinder = False

    source = tmp_path / "source.mp3"
    source.write_bytes(b"original audio")
    output = tmp_path / "episode.mp3"

    transcription_manager = MagicMock()
    transcription_manager.transcribe.return_value = [
        SimpleNamespace(sequence_num=0, start_time=0.0, end_time=10.0, text="hello")
    ]

    def fake_process_audio(_post: Post, out_path: str) -> AudioProcessResult:
        Path(out_path).write_bytes(b"ad-cut audio")
        return AudioProcessResult([(1_000, 2_000)], 600_000)

    audio_processor = MagicMock()
    audio_processor.process_audio.side_effect = fake_process_audio

    logger = logging.getLogger("test_atomic_output.llm_chapter_failure")
    status_manager = ProcessingStatusManager(MagicMock(), logger)

    processor = object.__new__(PodcastProcessor)
    processor.config = config
    processor.logger = logger
    processor.transcription_manager = transcription_manager
    processor.audio_processor = audio_processor
    processor.status_manager = status_manager
    processor._suppress_unprocessed_cleanup_for_guid = None
    processor._classify_ad_segments = MagicMock()
    processor._ensure_transcript_covers_audio = MagicMock()

    post = Post(
        id=42,
        feed_id=1,
        guid="guid-42",
        title="Episode",
        download_url="https://example.com/episode.mp3",
        description="00:00 Intro",
        unprocessed_audio_path=str(source),
    )
    job = ProcessingJob(
        id="job-42", post_guid="guid-42", status="running", total_steps=5
    )

    with (
        caplog.at_level(logging.ERROR, logger=logger.name),
        patch(
            "podcast_processor.podcast_processor.resolve_llm_path_chapters",
            return_value=([Chapter("c0", "Intro", 0, 10_000)], "description"),
        ),
        patch(
            "podcast_processor.podcast_processor.write_adjusted_chapters",
            side_effect=ChapterWriteError("boom"),
        ),
        patch(
            "podcast_processor.podcast_processor.get_audio_duration_ms",
            return_value=599_000,
        ),
        patch("podcast_processor.podcast_processor.writer_client") as proc_writer,
        patch(
            "podcast_processor.processing_status_manager.writer_client"
        ) as status_writer,
    ):
        proc_writer.update.return_value = SimpleNamespace(success=True)
        status_writer.action.return_value = SimpleNamespace(success=True)
        processor._perform_llm_based_processing(post, job, str(output))

    assert output.read_bytes() == b"ad-cut audio"
    update_payload = proc_writer.update.call_args.args[2]
    assert update_payload["processed_audio_path"] == str(output)
    assert "chapter_data" not in update_payload
    assert any(
        record.levelno == logging.ERROR
        and "Chapter embedding failed" in record.message
        and "job_id=job-42" in record.message
        for record in caplog.records
    )

    status_calls = [
        call.args[1]
        for call in status_writer.action.call_args_list
        if call.args[0] == "update_job_status"
    ]
    final_status = status_calls[-1]
    assert final_status["status"] == "completed"
    assert final_status["step_name"] == "Processing complete (chapter embedding failed)"
    assert (
        final_status["error_message"]
        == "Chapter embedding failed; ad-removed audio was kept: boom"
    )
    assert (
        processor._chapter_embedding_warning
        == "Chapter embedding failed; ad-removed audio was kept: boom"
    )


def test_process_alerts_chapters_not_written_when_llm_chapter_write_fails(
    tmp_path: Path,
) -> None:
    processor = object.__new__(PodcastProcessor)
    processor.config = create_standard_test_config()
    processor.logger = logging.getLogger("test_atomic_output.process_alert")
    processor.status_manager = MagicMock()
    processor.db_session = MagicMock()
    processor._chapter_embedding_warning = None

    output = tmp_path / "episode.mp3"

    feed = Feed(
        id=1,
        title="Feed",
        rss_url="https://example.com/feed.xml",
        ad_detection_strategy="llm",
        chapter_filter_strings=None,
        enable_llm_chapter_fallback_tagging=True,
        enable_profanity_bleeping=False,
    )
    post = Post(
        id=42,
        feed_id=1,
        guid="guid-42",
        title="Episode",
        download_url="https://example.com/episode.mp3",
        whitelisted=True,
        feed=feed,
    )
    job = ProcessingJob(
        id="job-42",
        post_guid="guid-42",
        status="running",
        current_step=4,
        total_steps=5,
    )
    processor.db_session.get.return_value = job

    def fake_steps(*_args, **_kwargs) -> None:
        output.write_bytes(b"ad-cut audio")
        with patch(
            "podcast_processor.podcast_processor.write_adjusted_chapters",
            side_effect=ChapterWriteError("boom"),
        ):
            processor._embed_llm_path_chapters(
                post=post,
                job_id="job-42",
                processed_audio_path=str(output),
                chapters_for_output=[Chapter("c0", "Intro", 0, 10_000)],
                chapter_source="description",
                removed_segments_sec=[],
            )

    processor._check_existing_processed_audio = MagicMock(return_value=False)
    processor._simulate_developer_processing = MagicMock(return_value=None)
    processor._handle_download_step = MagicMock()
    processor._acquire_processing_lock = MagicMock(return_value=str(output))
    processor._perform_processing_steps = MagicMock(side_effect=fake_steps)

    with (
        patch("app.notifications.notification_service") as mock_notifications,
        patch(
            "podcast_processor.podcast_processor.adopts_unrecorded_processed_audio",
            return_value=False,
        ),
    ):
        result = processor.process(post, job_id="job-42")

    assert result == str(output)
    assert output.read_bytes() == b"ad-cut audio"
    mock_notifications.notify_processing_succeeded.assert_not_called()
    mock_notifications.notify_processing_failed.assert_not_called()
    mock_notifications.notify_chapters_not_written.assert_called_once_with(
        post_guid="guid-42",
        post_title="Episode",
        feed_title="Feed",
        ad_windows_count=None,
        error_message="Chapter embedding failed; ad-removed audio was kept: boom",
    )
    assert processor._chapter_embedding_warning is None


def test_chapter_based_processing_discards_partial_on_chapter_failure(
    tmp_path: Path,
) -> None:
    processor = object.__new__(PodcastProcessor)
    processor.logger = logging.getLogger("test_atomic_output")
    processor.status_manager = MagicMock()
    processor._finalize_processing = MagicMock()

    source = tmp_path / "source.mp3"
    source.write_bytes(b"source audio")
    final = tmp_path / "final.mp3"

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


def _embed_chapters(processor: PodcastProcessor, output: Path) -> dict[str, Any]:
    return processor._embed_llm_path_chapters(
        post=Post(id=42, feed_id=1, guid="guid-42", title="Episode"),
        job_id="job-42",
        processed_audio_path=str(output),
        chapters_for_output=[Chapter("c0", "Intro", 0, 10_000)],
        chapter_source="description",
        removed_segments_sec=[],
    )


@pytest.fixture
def chapter_processor(monkeypatch: pytest.MonkeyPatch) -> PodcastProcessor:
    processor = object.__new__(PodcastProcessor)
    processor.logger = logging.getLogger("test_atomic_output.chapters")
    processor._chapter_embedding_warning = None
    monkeypatch.setattr(
        "podcast_processor.podcast_processor.get_audio_duration_ms", lambda _: 10_000
    )
    return processor


@pytest.mark.parametrize("rust_first", [False, True], ids=["python", "rust"])
@pytest.mark.parametrize("suffix", [".mp3", ".m4a"])
def test_chapter_write_that_fails_halfway_leaves_the_ad_cut_file_intact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chapter_processor: PodcastProcessor,
    suffix: str,
    rust_first: bool,
) -> None:
    output = tmp_path / f"{'t' * 240}{suffix}"
    output.write_bytes(b"ad-cut audio")
    seen: list[bytes] = []

    def damage(path: str | Path) -> None:
        assert Path(path).parent == tmp_path and Path(path).suffix == suffix
        seen.append(Path(path).read_bytes())
        Path(path).write_bytes(b"half")

    def rust_write(*, audio_path: Path, **_: Any) -> bool:
        damage(audio_path)
        return False

    def python_write(audio_path: str, _chapters: list[Chapter]) -> None:
        damage(audio_path)
        raise ChapterWriteError("disk full")

    writer = "podcast_processor.chapter_writer"
    monkeypatch.setattr(f"{writer}.rust_audio_enabled", lambda: rust_first)
    monkeypatch.setattr(f"{writer}.try_write_chapters", rust_write)
    monkeypatch.setattr(f"{writer}.write_chapters", python_write)

    result = _embed_chapters(chapter_processor, output)

    assert result["chapter_data"] is None
    assert "disk full" in result["warning_message"]
    assert output.read_bytes() == b"ad-cut audio"
    assert list(tmp_path.iterdir()) == [output]
    # The Python retry after a failed Rust write starts from intact audio.
    assert seen == [b"ad-cut audio"] * (2 if rust_first else 1)


def test_written_chapters_replace_the_ad_cut_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chapter_processor: PodcastProcessor,
) -> None:
    output = tmp_path / "episode.mp3"
    output.write_bytes(b"ad-cut audio")
    output.chmod(0o640)

    def write(audio_path: str, _chapters: list[Chapter]) -> None:
        assert output.read_bytes() == b"ad-cut audio"
        with Path(audio_path).open("ab") as handle:
            handle.write(b" + chapters")

    writer = "podcast_processor.chapter_writer"
    monkeypatch.setattr(f"{writer}.rust_audio_enabled", lambda: False)
    monkeypatch.setattr(f"{writer}.write_chapters", write)

    result = _embed_chapters(chapter_processor, output)

    assert result["chapter_data"] is not None
    assert output.read_bytes() == b"ad-cut audio + chapters"
    assert output.stat().st_mode & 0o777 == 0o640
    assert list(tmp_path.iterdir()) == [output]
