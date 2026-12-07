"""Tests for byte-level audio container detection and M4A audio cutting/bleeping."""

from pathlib import Path

from podcast_processor.audio_format import (
    detect_audio_container,
    extension_for_container,
)


def test_detect_real_container_ignores_misleading_extension() -> None:
    sample = Path(__file__).parent / "data" / "count_0_99_aac.mp3"
    assert detect_audio_container(str(sample)) == "mp4"
    assert extension_for_container("mp4") == ".m4a"


def test_detect_mp3_id3_raw_frame_sync_unknown_and_missing(tmp_path: Path) -> None:
    sample = Path(__file__).parent / "data" / "count_0_99.mp3"
    assert detect_audio_container(str(sample)) == "mp3"
    assert extension_for_container("mp3") == ".mp3"

    raw_mpeg = tmp_path / "raw.mp3"
    raw_mpeg.write_bytes(b"\xff\xfb\x90\x00padding_audio")
    assert detect_audio_container(str(raw_mpeg)) == "mp3"

    unknown = tmp_path / "unknown.mp3"
    unknown.write_bytes(b"not audio")
    assert detect_audio_container(str(unknown)) == "unknown"
    assert extension_for_container("unknown") is None

    assert detect_audio_container(str(tmp_path / "missing.mp3")) == "unknown"


def test_cut_m4a_exact_keeps_mp4_container(tmp_path: Path, monkeypatch) -> None:
    from podcast_processor.audio import clip_segments_exact

    monkeypatch.setattr(
        "podcast_processor.audio.try_cut_audio", lambda **_kwargs: False
    )
    source = Path(__file__).parent / "data" / "count_0_99_aac.mp3"
    output = tmp_path / "cut.m4a"
    clip_segments_exact([(1000, 99_000)], str(source), str(output))
    assert detect_audio_container(str(output)) == "mp4"


def test_cut_m4a_with_fade_keeps_mp4_container(tmp_path: Path, monkeypatch) -> None:
    from podcast_processor.audio import clip_segments_with_fade

    monkeypatch.setattr(
        "podcast_processor.audio.try_cut_audio", lambda **_kwargs: False
    )
    source = Path(__file__).parent / "data" / "count_0_99_aac.mp3"
    output = tmp_path / "cut_fade.m4a"
    clip_segments_with_fade([(2000, 98_000)], 200, str(source), str(output))
    assert detect_audio_container(str(output)) == "mp4"


def test_bleep_m4a_keeps_mp4_container(tmp_path: Path, monkeypatch) -> None:
    from podcast_processor.audio import overlay_beeps_with_ducking

    monkeypatch.setattr(
        "podcast_processor.audio.try_bleep_audio", lambda **_kwargs: False
    )
    source = Path(__file__).parent / "data" / "count_0_99_aac.mp3"
    output = tmp_path / "bleeped.m4a"
    overlay_beeps_with_ducking([(1000, 1500)], str(source), str(output))
    assert detect_audio_container(str(output)) == "mp4"
