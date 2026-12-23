"""Tests for byte-level audio container detection."""

from pathlib import Path

from podcast_processor.audio_format import detect_audio_container


def test_detect_real_container_ignores_misleading_extension() -> None:
    sample = Path(__file__).parent / "data" / "count_0_99_aac.mp3"
    assert detect_audio_container(str(sample)) == "mp4"


def test_detect_mp3_id3_raw_frame_sync_unknown_and_missing(tmp_path: Path) -> None:
    sample = Path(__file__).parent / "data" / "count_0_99.mp3"
    assert detect_audio_container(str(sample)) == "mp3"

    raw_mpeg = tmp_path / "raw.mp3"
    raw_mpeg.write_bytes(b"\xff\xfb\x90\x00padding_audio")
    assert detect_audio_container(str(raw_mpeg)) == "mp3"

    padded = tmp_path / "padded.mp3"
    padded.write_bytes(b"\x00" * 512 + b"\xff\xfb\x90\x00padding_audio")
    assert detect_audio_container(str(padded)) == "unknown"

    unknown = tmp_path / "unknown.mp3"
    unknown.write_bytes(b"not audio")
    assert detect_audio_container(str(unknown)) == "unknown"

    assert detect_audio_container(str(tmp_path / "missing.mp3")) == "unknown"
