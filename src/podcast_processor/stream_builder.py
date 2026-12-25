"""Transcript CSV and merged transcript + audio stream builders for spans mode."""

from __future__ import annotations

import csv
import logging
from io import StringIO
from pathlib import Path
from typing import Any

from jinja2 import Template

logger = logging.getLogger("global_logger")

_SRC_DIR = Path(__file__).resolve().parent.parent

SPANS_CSV_SYSTEM_PROMPT_PATH = _SRC_DIR / "spans_system_prompt.txt"
SPANS_CSV_USER_PROMPT_TEMPLATE_PATH = _SRC_DIR / "spans_user_prompt.jinja"
SPANS_ENRICHED_SYSTEM_PROMPT_PATH = _SRC_DIR / "enriched_oneshot_system_prompt.txt"
SPANS_ENRICHED_USER_PROMPT_TEMPLATE_PATH = (
    _SRC_DIR / "enriched_oneshot_user_prompt.jinja"
)


def _segment_speaker(segment: Any) -> str | None:
    """Read speaker label across both main's ``speaker_label`` and legacy ``speaker``."""
    return getattr(segment, "speaker_label", None) or getattr(segment, "speaker", None)


def has_speaker_labels(transcript_segments: list[Any]) -> bool:
    """Return True if transcript segments include speaker diarization labels."""
    return any(bool(_segment_speaker(seg)) for seg in transcript_segments[:20])


def build_transcript_csv(segments: list[Any]) -> str:
    """Build transcript CSV using segment-provided time boundaries (live format)."""
    output = StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n", quoting=csv.QUOTE_NONNUMERIC)
    writer.writerow(["start_time", "end_time", "text"])

    for seg in segments:
        writer.writerow(
            [round(seg.start_time, 4), round(seg.end_time, 4), seg.text.strip()]
        )

    return output.getvalue().rstrip("\n")


def build_merged_stream(
    transcript_segments: list[Any],
    audio_segments: list[Any],
    min_music_duration: float = 0.5,
    min_silence_duration: float = 2.0,
) -> str:
    """Build a merged stream of speech + music/silence markers, sorted by time.

    Only includes music and silence (noEnergy) markers above minimum durations.
    Speech segments from INA are excluded since we have the full transcript.
    """
    items: list[tuple[float, float, str]] = []  # (start, end, formatted_line)

    # Add transcript segments with speaker labels
    for seg in transcript_segments:
        speaker = _segment_speaker(seg) or "?"
        text = seg.text.strip() if seg.text else ""
        items.append(
            (
                seg.start_time,
                seg.end_time,
                f"[{seg.start_time:.1f}-{seg.end_time:.1f}] {speaker}: {text}",
            )
        )

    # Add music and silence markers from INA
    for aseg in audio_segments:
        dur = aseg.end_time - aseg.start_time
        if aseg.label == "music" and dur >= min_music_duration:
            items.append(
                (
                    aseg.start_time,
                    aseg.end_time,
                    f"[{aseg.start_time:.1f}-{aseg.end_time:.1f}] [MUSIC] ({dur:.1f}s)",
                )
            )
        elif aseg.label == "noEnergy" and dur >= min_silence_duration:
            items.append(
                (
                    aseg.start_time,
                    aseg.end_time,
                    f"[{aseg.start_time:.1f}-{aseg.end_time:.1f}] [SILENCE] ({dur:.1f}s)",
                )
            )

    # Sort by start time
    items.sort(key=lambda x: x[0])

    return "\n".join(line for _, _, line in items)


def format_spans_position_note(
    *,
    chunk: list[Any],
    chunk_index: int,
    total_chunks: int,
    total_duration: float,
) -> str:
    """Format the chunk position note for multi-chunk spans prompts."""
    if total_chunks <= 1 or not chunk:
        return ""
    chunk_start = chunk[0].start_time
    chunk_end = chunk[-1].end_time
    return (
        f"[This is chunk {chunk_index + 1} of {total_chunks}, "
        f"covering {chunk_start:.0f}s to {chunk_end:.0f}s of {total_duration:.0f}s total]"
    )


def load_spans_prompts(*, enriched: bool) -> tuple[str, Template]:
    """Load the verbatim spans system prompt and user prompt Jinja template."""
    if enriched:
        system_prompt = SPANS_ENRICHED_SYSTEM_PROMPT_PATH.read_text(encoding="utf-8")
        user_template = Template(
            SPANS_ENRICHED_USER_PROMPT_TEMPLATE_PATH.read_text(encoding="utf-8")
        )
        return system_prompt, user_template

    system_prompt = SPANS_CSV_SYSTEM_PROMPT_PATH.read_text(encoding="utf-8")
    user_template = Template(
        SPANS_CSV_USER_PROMPT_TEMPLATE_PATH.read_text(encoding="utf-8")
    )
    return system_prompt, user_template


def render_spans_user_prompt(
    *,
    chunk: list[Any],
    post: Any,
    total_duration: float,
    chunk_index: int,
    total_chunks: int,
    enriched: bool,
    audio_segments: list[Any] | None = None,
) -> str:
    """Render the verbatim spans user prompt (enriched merged stream or CSV)."""
    _, user_template = load_spans_prompts(enriched=enriched)
    position_note = format_spans_position_note(
        chunk=chunk,
        chunk_index=chunk_index,
        total_chunks=total_chunks,
        total_duration=total_duration,
    )
    title = getattr(post, "title", None) or "Unknown"
    description = getattr(post, "description", None) or "No description available"

    if enriched:
        chunk_audio = audio_segments or []
        if total_chunks > 1 and chunk:
            chunk_start = float(chunk[0].start_time)
            chunk_end = float(chunk[-1].end_time)
            chunk_audio = [
                aseg
                for aseg in chunk_audio
                if aseg.end_time >= chunk_start and aseg.start_time <= chunk_end
            ]
        merged_stream = build_merged_stream(chunk, chunk_audio)
        return user_template.render(
            podcast_title=title,
            podcast_description=description,
            duration=f"{total_duration:.0f}",
            position_note=position_note,
            transcript=merged_stream,
        )

    transcript_csv = build_transcript_csv(chunk)
    return user_template.render(
        title=title,
        description=description,
        duration=f"{total_duration:.1f}",
        position_note=position_note,
        transcript=transcript_csv,
    )
