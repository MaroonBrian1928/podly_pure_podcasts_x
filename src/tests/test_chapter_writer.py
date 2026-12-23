import pytest

from podcast_processor.chapter_reader import Chapter
from podcast_processor.chapter_writer import (
    ChapterWriteError,
    fill_chapter_gaps,
    recalculate_chapter_times,
    write_adjusted_chapters,
    write_chapters,
)


def _mp4_top_level_box_offsets(data: bytes) -> dict[bytes, int]:
    offsets: dict[bytes, int] = {}
    cursor = 0
    while cursor + 8 <= len(data):
        size32 = int.from_bytes(data[cursor : cursor + 4], "big")
        kind = data[cursor + 4 : cursor + 8]
        offsets.setdefault(kind, cursor)
        if size32 == 1:
            if cursor + 16 > len(data):
                break
            box_size = int.from_bytes(data[cursor + 8 : cursor + 16], "big")
        elif size32 == 0:
            box_size = len(data) - cursor
        else:
            box_size = size32
        if box_size < 8 or cursor + box_size > len(data):
            break
        cursor += box_size
    return offsets


def _strip_id3v2_header(data: bytes) -> bytes:
    if len(data) >= 10 and data[:3] == b"ID3":
        size = (
            ((data[6] & 0x7F) << 21)
            | ((data[7] & 0x7F) << 14)
            | ((data[8] & 0x7F) << 7)
            | (data[9] & 0x7F)
        )
        return data[10 + size :]
    return data


def test_m4a_named_mp3_chapter_round_trip(tmp_path, monkeypatch) -> None:
    import os
    import stat
    from pathlib import Path
    from shutil import copyfile

    from podcast_processor.audio import get_audio_duration_ms
    from podcast_processor.chapter_reader import read_chapters

    monkeypatch.setattr(
        "podcast_processor.chapter_reader.try_read_chapters", lambda _path: None
    )
    audio = tmp_path / "episode.mp3"
    copyfile(Path(__file__).parent / "data" / "count_0_99_aac.mp3", audio)
    os.chmod(audio, 0o644)
    duration_ms = get_audio_duration_ms(str(audio))
    assert duration_ms is not None and duration_ms > 5_000

    write_chapters(
        str(audio),
        [
            Chapter("intro", "Intro", 2_000, 5_000),
            Chapter("main", "Main", 5_000, 10_000),
        ],
    )
    assert stat.S_IMODE(audio.stat().st_mode) == 0o644
    boxes = _mp4_top_level_box_offsets(audio.read_bytes())
    assert b"moov" in boxes and b"mdat" in boxes
    assert boxes[b"moov"] < boxes[b"mdat"]

    chapters = read_chapters(str(audio))
    assert [chapter.title for chapter in chapters] == ["Intro", "Main"]
    # MP4 chapters are gap-filled just like MP3 chapters.
    assert chapters[0].start_time_ms == 0
    assert abs(chapters[-1].end_time_ms - duration_ms) <= 50


def test_m4a_named_mp3_round_trip_via_rust_sidecar(tmp_path) -> None:
    import os
    import stat
    from pathlib import Path
    from shutil import copyfile

    import pytest

    from shared.rust_sidecar import (
        rust_tools_bin,
        try_read_chapters,
        try_write_chapters,
    )

    if not rust_tools_bin().exists():
        pytest.skip("podly_tools binary not built")

    audio = tmp_path / "episode.mp3"
    copyfile(Path(__file__).parent / "data" / "count_0_99_aac.mp3", audio)
    os.chmod(audio, 0o644)
    wrote = try_write_chapters(
        audio_path=audio,
        chapters=[
            {"title": "Intro", "start_time_ms": 1_000, "end_time_ms": 5_000},
            {"title": "Main", "start_time_ms": 5_000, "end_time_ms": 10_000},
        ],
        removed_windows=[],
    )
    assert wrote is True
    assert stat.S_IMODE(audio.stat().st_mode) == 0o644
    boxes = _mp4_top_level_box_offsets(audio.read_bytes())
    assert b"moov" in boxes and b"mdat" in boxes
    assert boxes[b"moov"] < boxes[b"mdat"]

    read_back = try_read_chapters(audio)
    assert read_back is not None
    assert [chapter["title"] for chapter in read_back] == ["Intro", "Main"]
    assert read_back[0]["start_time_ms"] == 0


@pytest.mark.parametrize("writer", ["python", "rust"])
def test_m4a_chapter_titles_survive_backslashes_and_line_breaks(
    tmp_path, monkeypatch, writer
) -> None:
    from pathlib import Path
    from shutil import copyfile

    from podcast_processor.chapter_reader import read_chapters
    from shared.rust_sidecar import rust_tools_bin, try_write_chapters

    titles = {
        "Ends in backslash\\": "Ends in backslash",
        "Two\\\\": "Two",
        "One\r\nTwo\rThree\nFour": "One Two Three Four",
        "Break after backslash\\\nnext": "Break after backslash\\ next",
        "a=b;c#d\\e": "a=b;c#d\\e",
        "Last": "Last",
    }
    audio = tmp_path / "episode.mp3"
    copyfile(Path(__file__).parent / "data" / "count_0_99_aac.mp3", audio)
    if writer == "rust":
        if not rust_tools_bin().exists():
            pytest.skip("podly_tools binary not built")
        assert try_write_chapters(
            audio_path=audio,
            chapters=[
                {
                    "title": title,
                    "start_time_ms": index * 1_000,
                    "end_time_ms": (index + 1) * 1_000,
                }
                for index, title in enumerate(titles)
            ],
            removed_windows=[],
        )
    else:
        write_chapters(
            str(audio),
            [
                Chapter(f"c{index}", title, index * 1_000, (index + 1) * 1_000)
                for index, title in enumerate(titles)
            ],
        )

    monkeypatch.setattr(
        "podcast_processor.chapter_reader.try_read_chapters", lambda _path: None
    )
    assert [chapter.title for chapter in read_chapters(str(audio))] == list(
        titles.values()
    )


def test_m4a_chapter_rewrite_drops_old_chapter_track_and_keeps_cover_art(
    tmp_path, monkeypatch
) -> None:
    import json
    import subprocess
    from pathlib import Path

    from podcast_processor.chapter_reader import read_chapters
    from shared.rust_sidecar import rust_tools_bin, try_write_chapters

    monkeypatch.setattr(
        "podcast_processor.chapter_reader.try_read_chapters", lambda _path: None
    )
    source = Path(__file__).parent / "data" / "count_0_99_aac.mp3"
    cover = tmp_path / "cover.jpg"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=64x64:d=1",
            "-frames:v",
            "1",
            str(cover),
        ],
        check=True,
    )
    initial_meta = tmp_path / "initial.ffmeta"
    initial_meta.write_text(
        ";FFMETADATA1\n"
        "[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=5000\ntitle=Old 1\n"
        "[CHAPTER]\nTIMEBASE=1/1000\nSTART=5000\nEND=10000\ntitle=Old 2\n",
        encoding="utf-8",
    )
    audio = tmp_path / "episode.mp3"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-i",
            str(source),
            "-i",
            str(cover),
            "-i",
            str(initial_meta),
            "-map",
            "0:a",
            "-map",
            "1:v",
            "-map_chapters",
            "2",
            "-c:a",
            "copy",
            "-c:v",
            "mjpeg",
            "-disposition:v:0",
            "attached_pic",
            "-movflags",
            "+faststart",
            "-f",
            "mp4",
            str(audio),
        ],
        check=True,
    )

    def _probe(path: Path) -> dict:
        out = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-print_format",
                "json",
                "-show_streams",
                "-show_chapters",
                str(path),
            ],
            text=True,
        )
        return json.loads(out)

    write_chapters(
        str(audio),
        [
            Chapter("c0", "New 1", 0, 4_000),
            Chapter("c1", "New 2", 4_000, 10_000),
        ],
    )
    probed = _probe(audio)
    streams = probed["streams"]
    assert sum(1 for s in streams if s["codec_type"] == "audio") == 1
    data_streams = [s for s in streams if s["codec_type"] == "data"]
    assert len(data_streams) == 1
    assert data_streams[0].get("codec_tag_string") != "gpmd"
    assert (
        sum(
            1
            for s in streams
            if s["codec_type"] == "video"
            and s.get("disposition", {}).get("attached_pic") == 1
        )
        == 1
    )
    assert [c.title for c in read_chapters(str(audio))] == ["New 1", "New 2"]

    if rust_tools_bin().exists():
        wrote = try_write_chapters(
            audio_path=audio,
            chapters=[{"title": "Final", "start_time_ms": 0, "end_time_ms": 10_000}],
            removed_windows=[],
        )
        assert wrote is True
        probed_after_rust = _probe(audio)
        streams_after_rust = probed_after_rust["streams"]
        assert sum(1 for s in streams_after_rust if s["codec_type"] == "audio") == 1
        rust_data = [s for s in streams_after_rust if s["codec_type"] == "data"]
        assert len(rust_data) == 1
        assert rust_data[0].get("codec_tag_string") != "gpmd"
        assert (
            sum(
                1
                for s in streams_after_rust
                if s["codec_type"] == "video"
                and s.get("disposition", {}).get("attached_pic") == 1
            )
            == 1
        )
        assert [c.title for c in read_chapters(str(audio))] == ["Final"]


def test_padded_mp3_with_leading_zeros_falls_back_to_mp3_writer(
    tmp_path, monkeypatch
) -> None:
    from pathlib import Path

    from podcast_processor.audio_format import detect_audio_container
    from podcast_processor.chapter_reader import read_chapters

    monkeypatch.setattr(
        "podcast_processor.chapter_reader.try_read_chapters", lambda _path: None
    )
    raw = _strip_id3v2_header(
        (Path(__file__).parent / "data" / "count_0_99.mp3").read_bytes()
    )
    assert raw[:1] == b"\xff" and (raw[1] & 0xE0) == 0xE0

    audio = tmp_path / "padded.mp3"
    audio.write_bytes(b"\x00" * 512 + raw)
    assert detect_audio_container(str(audio)) == "unknown"

    write_chapters(str(audio), [Chapter("intro", "Intro", 0, 1_000)])
    chapters = read_chapters(str(audio))
    assert [chapter.title for chapter in chapters] == ["Intro"]


def test_mp4_chapter_reader_rounds_half_away_from_zero(monkeypatch) -> None:
    import json
    from types import SimpleNamespace

    from podcast_processor.chapter_reader import _read_chapters_mp4

    payload = {
        "chapters": [
            {
                "start_time": "0.0005",
                "end_time": "0.0025",
                "tags": {"title": "HalfUp"},
            }
        ]
    }
    monkeypatch.setattr(
        "podcast_processor.chapter_reader.subprocess.run",
        lambda *_args, **_kwargs: SimpleNamespace(stdout=json.dumps(payload)),
    )
    chapters = _read_chapters_mp4("/tmp/fake.mp3")
    assert len(chapters) == 1
    assert chapters[0].start_time_ms == 1
    assert chapters[0].end_time_ms == 3


def test_invalid_non_audio_raises_chapter_write_error(tmp_path) -> None:
    import pytest

    audio = tmp_path / "unknown.mp3"
    audio.write_bytes(b"not audio")
    with pytest.raises(ChapterWriteError):
        write_chapters(str(audio), [Chapter("intro", "Intro", 0, 1000)])


def test_fill_chapter_gaps_extends_first_chapter_to_zero() -> None:
    chapters = [
        Chapter("c1", "Intro", 5_000, 60_000),
        Chapter("c2", "Body", 60_000, 120_000),
    ]

    filled = fill_chapter_gaps(chapters, audio_duration_ms=120_000)

    assert filled[0].start_time_ms == 0
    assert filled[0].end_time_ms == 60_000
    assert filled[1].start_time_ms == 60_000
    assert filled[1].end_time_ms == 120_000


def test_fill_chapter_gaps_extends_last_chapter_to_audio_end() -> None:
    chapters = [
        Chapter("c1", "Intro", 0, 60_000),
        Chapter("c2", "Body", 60_000, 100_000),
    ]

    filled = fill_chapter_gaps(chapters, audio_duration_ms=180_000)

    assert filled[-1].end_time_ms == 180_000


def test_fill_chapter_gaps_no_op_when_already_spans_file() -> None:
    chapters = [
        Chapter("c1", "Intro", 0, 60_000),
        Chapter("c2", "Body", 60_000, 120_000),
    ]

    filled = fill_chapter_gaps(chapters, audio_duration_ms=120_000)

    assert filled == chapters


def test_fill_chapter_gaps_handles_unknown_audio_duration() -> None:
    chapters = [
        Chapter("c1", "Intro", 5_000, 60_000),
    ]

    filled = fill_chapter_gaps(chapters, audio_duration_ms=0)

    # First chapter is still pulled back to 0 even without a known duration.
    assert filled[0].start_time_ms == 0
    # Last chapter end is left alone when duration is unknown.
    assert filled[0].end_time_ms == 60_000


def test_recalculate_chapter_times_shrinks_chapter_when_cut_occurs_inside() -> None:
    chapters = [
        Chapter("c1", "Long section", 0, 600_000),
        Chapter("c2", "Later section", 600_000, 900_000),
    ]

    adjusted = recalculate_chapter_times(chapters, removed_segments=[(100.0, 130.0)])

    assert [c.start_time_ms for c in adjusted] == [0, 570_000]
    assert [c.end_time_ms for c in adjusted] == [570_000, 870_000]


def test_recalculate_chapter_times_offsets_each_marker_by_prior_removed_audio() -> None:
    chapters = [
        Chapter("c1", "Intro", 0, 120_000),
        Chapter("c2", "Segment A", 120_000, 240_000),
        Chapter("c3", "Segment B", 240_000, 360_000),
    ]

    adjusted = recalculate_chapter_times(
        chapters,
        removed_segments=[
            (30.0, 40.0),
            (150.0, 170.0),
        ],
    )

    assert [c.start_time_ms for c in adjusted] == [0, 110_000, 210_000]
    assert [c.end_time_ms for c in adjusted] == [110_000, 210_000, 330_000]


def test_recalculate_chapter_times_merges_overlapping_removed_windows() -> None:
    chapters = [
        Chapter("c1", "Part 1", 0, 400_000),
        Chapter("c2", "Part 2", 400_000, 800_000),
    ]

    adjusted = recalculate_chapter_times(
        chapters,
        removed_segments=[
            (100.0, 180.0),
            (150.0, 220.0),
        ],
    )

    # Unique removed duration is 120 seconds, not 150 seconds.
    assert [c.start_time_ms for c in adjusted] == [0, 280_000]
    assert [c.end_time_ms for c in adjusted] == [280_000, 680_000]


def test_write_adjusted_chapters_uses_rust_when_enabled(monkeypatch) -> None:
    calls = []

    def fake_write_chapters(**kwargs) -> bool:
        calls.append(kwargs)
        return True

    monkeypatch.setattr(
        "podcast_processor.chapter_writer.rust_audio_enabled", lambda: True
    )
    monkeypatch.setattr(
        "podcast_processor.chapter_writer.try_write_chapters", fake_write_chapters
    )

    write_adjusted_chapters(
        "/tmp/audio.mp3",
        [Chapter("c1", "Intro", 0, 120_000)],
        [(10.0, 20.0)],
    )

    assert calls[0]["chapters"] == [
        {"title": "Intro", "start_time_ms": 0, "end_time_ms": 110_000}
    ]


def test_write_adjusted_chapters_skips_rust_payload_when_flag_off(monkeypatch) -> None:
    """When the Rust audio flag is off we shouldn't waste cycles serializing
    the chapter list into a dict payload that the wrapper would immediately
    discard. Tracks the regression behind the chapter-writer cleanup."""

    def fail_if_called(**_kwargs) -> bool:
        raise AssertionError("try_write_chapters must not run when flag is off")

    written: list[tuple[str, list]] = []

    def fake_write_chapters(path, chapters) -> None:
        written.append((path, chapters))

    monkeypatch.setattr(
        "podcast_processor.chapter_writer.rust_audio_enabled", lambda: False
    )
    monkeypatch.setattr(
        "podcast_processor.chapter_writer.try_write_chapters", fail_if_called
    )
    monkeypatch.setattr(
        "podcast_processor.chapter_writer.write_chapters", fake_write_chapters
    )

    write_adjusted_chapters(
        "/tmp/audio.mp3",
        [Chapter("c1", "Intro", 0, 120_000)],
        [(10.0, 20.0)],
    )

    assert written == [
        ("/tmp/audio.mp3", [Chapter("c1", "Intro", 0, 110_000)]),
    ]


def test_serialize_chapters_for_output_spans_full_audio(monkeypatch) -> None:
    """`chapter_data["chapters_for_output"]` must always span the processed
    audio file. Otherwise the UI shows a first chapter that starts mid-speech
    (e.g. 00:02 instead of 00:00) and players that require gap-free chapters
    silently drop the markup.
    """
    from podcast_processor.podcast_processor import _serialize_chapters_for_output

    monkeypatch.setattr(
        "podcast_processor.podcast_processor.get_audio_duration_ms",
        lambda _path: 600_000,
    )

    chapters = [
        Chapter("c1", "Intro to the case", 1_960, 182_960),
        Chapter("c2", "Later", 182_960, 540_000),
    ]

    result = _serialize_chapters_for_output(chapters, "/tmp/processed.mp3")

    assert result == [
        {"title": "Intro to the case", "start_time": 0.0, "end_time": 183.0},
        {"title": "Later", "start_time": 183.0, "end_time": 600.0},
    ]


def test_chapter_clamps_end_before_start() -> None:
    """Reading a malformed CHAP frame shouldn't propagate an end < start state
    that later breaks mutagen on write-back. We clamp end up to start instead
    of raising so existing files keep loading."""
    c = Chapter("c1", "Backwards", 60_000, 10_000)
    assert c.start_time_ms == 60_000
    assert c.end_time_ms == 60_000
