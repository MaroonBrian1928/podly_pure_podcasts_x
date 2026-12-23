"""Read chapter metadata from audio files.

MP3 chapters are read from ID3 ``CHAP`` frames; MP4/``M4A`` chapters are read
via ffprobe. The container is sniffed from the file's bytes rather than
trusting the extension, since podcast hosts often serve MP4/AAC audio under a
``.mp3`` name.
"""

import json
import logging
import math
import subprocess
from dataclasses import dataclass
from pathlib import Path

from mutagen.id3 import CHAP, ID3
from mutagen.mp3 import MP3

from podcast_processor.audio_format import detect_audio_container
from shared.rust_sidecar import try_read_chapters

logger = logging.getLogger("global_logger")


@dataclass
class Chapter:
    """Represents a chapter in an audio file."""

    element_id: str
    title: str
    start_time_ms: int
    end_time_ms: int

    def __post_init__(self) -> None:
        # Some ID3 producers write end_time < start_time. Clamp rather than
        # raise so we don't break reads of malformed files; downstream writers
        # would otherwise hand mutagen an invalid CHAP frame.
        if self.end_time_ms < self.start_time_ms:
            logger.warning(
                "Clamping chapter '%s' end_time_ms %d -> %d (start_time_ms)",
                self.title,
                self.end_time_ms,
                self.start_time_ms,
            )
            self.end_time_ms = self.start_time_ms


def read_chapters(audio_path: str) -> list[Chapter]:
    """
    Read chapters from an audio file, choosing the reader by real container.

    Args:
        audio_path: Path to the audio file

    Returns:
        List of Chapter objects, sorted by start time.
        Returns empty list if no chapters are found or the file cannot be read.
    """
    rust_chapters = try_read_chapters(Path(audio_path))
    if rust_chapters is not None:
        return [
            Chapter(
                element_id=chapter["element_id"],
                title=chapter["title"],
                start_time_ms=chapter["start_time_ms"],
                end_time_ms=chapter["end_time_ms"],
            )
            for chapter in rust_chapters
        ]

    if detect_audio_container(audio_path) == "mp4":
        return _read_chapters_mp4(audio_path)

    chapters: list[Chapter] = []

    try:
        audio = MP3(audio_path, ID3=ID3)
        if audio.tags is None:
            logger.debug("No ID3 tags found in %s", audio_path)
            return []

        for _, frame in audio.tags.items():
            if not isinstance(frame, CHAP):
                continue

            element_id = frame.element_id
            start_time_ms = frame.start_time
            end_time_ms = frame.end_time

            # Extract title from sub-frames (TIT2)
            title = ""
            if frame.sub_frames:
                for sub_frame in frame.sub_frames.values():
                    if sub_frame.FrameID == "TIT2":
                        title = str(sub_frame.text[0]) if sub_frame.text else ""
                        break

            if not title:
                title = element_id

            chapters.append(
                Chapter(
                    element_id=element_id,
                    title=title,
                    start_time_ms=start_time_ms,
                    end_time_ms=end_time_ms,
                )
            )

        # Sort by start time
        chapters.sort(key=lambda c: c.start_time_ms)

        logger.info("Found %d chapters in %s", len(chapters), audio_path)
        for chapter in chapters:
            logger.debug(
                "  Chapter: %s (%d ms - %d ms)",
                chapter.title,
                chapter.start_time_ms,
                chapter.end_time_ms,
            )

    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to read chapters from %s: %s", audio_path, e)
        return []

    return chapters


def _round_seconds_to_ms(seconds: float) -> int:
    """Round seconds to milliseconds half-away-from-zero, matching Rust's f64::round."""
    ms = seconds * 1000.0
    if ms < 0:
        return 0
    return math.floor(ms + 0.5)


def _read_chapters_mp4(audio_path: str) -> list[Chapter]:
    """Read chapters from an MP4/M4A file using ffprobe."""
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-print_format",
                "json",
                "-show_chapters",
                audio_path,
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        entries = json.loads(result.stdout).get("chapters", [])
    except (
        OSError,
        subprocess.CalledProcessError,
        ValueError,
        TypeError,
    ) as exc:
        logger.warning("Failed to read chapters from %s: %s", audio_path, exc)
        return []

    chapters: list[Chapter] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        try:
            start_ms = _round_seconds_to_ms(float(entry["start_time"]))
            end_ms = _round_seconds_to_ms(float(entry["end_time"]))
        except KeyError, ValueError, TypeError:
            continue
        element_id = f"chp{index}"
        tags = entry.get("tags")
        raw_title = tags.get("title") if isinstance(tags, dict) else None
        title = str(raw_title) if raw_title else element_id
        chapters.append(
            Chapter(
                element_id=element_id,
                title=title,
                start_time_ms=start_ms,
                end_time_ms=end_ms,
            )
        )

    chapters.sort(key=lambda chapter: chapter.start_time_ms)
    logger.info("Found %d chapters in %s", len(chapters), audio_path)
    return chapters
