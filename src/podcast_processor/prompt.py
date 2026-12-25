from dataclasses import dataclass
from typing import Any

from podcast_processor.cue_detector import CueDetector
from podcast_processor.transcribe import Segment
from shared.audio_segment_utils import prompt_audio_marker_label

DEFAULT_SYSTEM_PROMPT_PATH = "src/system_prompt.txt"
DEFAULT_USER_PROMPT_TEMPLATE_PATH = "src/user_prompt.jinja"

_cue_detector = CueDetector()


@dataclass(frozen=True)
class PromptAudioMarker:
    start: float
    end: float
    label: str


def _format_segment_prefix(segment: Segment) -> str:
    prefix = f"[{segment.start}]"
    if segment.speaker_label:
        prefix += f"[speaker={segment.speaker_label}]"
    return prefix


def build_prompt_audio_markers(audio_segments: list[Any]) -> list[PromptAudioMarker]:
    markers: list[PromptAudioMarker] = []

    for audio_segment in audio_segments:
        label = prompt_audio_marker_label(getattr(audio_segment, "label", None))
        if label is None:
            continue

        start_raw = getattr(audio_segment, "start_time", None)
        end_raw = getattr(audio_segment, "end_time", None)
        if start_raw is None or end_raw is None:
            continue

        try:
            start_time = float(start_raw)
            end_time = float(end_raw)
        except TypeError, ValueError:
            continue

        if end_time <= start_time:
            continue

        markers.append(PromptAudioMarker(start=start_time, end=end_time, label=label))

    return markers


def transcript_excerpt_for_prompt(
    segments: list[Segment],
    includes_start: bool,
    includes_end: bool,
    audio_markers: list[PromptAudioMarker] | None = None,
) -> str:
    entries: list[tuple[float, int, str]] = []

    for audio_marker in audio_markers or []:
        duration_seconds = max(0.0, float(audio_marker.end) - float(audio_marker.start))
        entries.append(
            (
                float(audio_marker.start),
                0,
                f"[{audio_marker.start}] [{audio_marker.label}] ({duration_seconds:.1f}s)",
            )
        )

    for segment in segments:
        entries.append(
            (
                float(segment.start),
                1,
                f"{_format_segment_prefix(segment)} "
                f"{_cue_detector.highlight_cues(segment.text)}",
            )
        )

    excerpts = [
        entry[2] for entry in sorted(entries, key=lambda item: (item[0], item[1]))
    ]
    if includes_start:
        excerpts.insert(0, "[TRANSCRIPT START]")
    if includes_end:
        excerpts.append("[TRANSCRIPT END]")

    return "\n".join(excerpts)


def build_speaker_context_for_prompt(segments: list[Segment]) -> str:
    speaker_stats: dict[str, dict[str, float | int]] = {}

    for segment in segments:
        speaker_label = (segment.speaker_label or "").strip()
        if not speaker_label:
            continue

        stats = speaker_stats.setdefault(
            speaker_label, {"duration": 0.0, "segments": 0}
        )
        stats["duration"] += max(0.0, float(segment.end) - float(segment.start))
        stats["segments"] += 1

    if not speaker_stats:
        return ""

    ranked_speakers = sorted(
        speaker_stats.items(),
        key=lambda item: (float(item[1]["duration"]), int(item[1]["segments"])),
        reverse=True,
    )

    total_duration = sum(float(stats["duration"]) for _, stats in ranked_speakers)
    total_segments = sum(int(stats["segments"]) for _, stats in ranked_speakers)
    use_duration = total_duration > 0.0
    total_basis = total_duration if use_duration else float(total_segments)

    speaker_summaries = []
    for speaker_label, stats in ranked_speakers[:2]:
        basis_value = (
            float(stats["duration"]) if use_duration else int(stats["segments"])
        )
        share_pct = round((basis_value / total_basis) * 100) if total_basis else 0
        speaker_summaries.append(f"{speaker_label} ({share_pct}%)")

    if len(speaker_summaries) == 1:
        dominant_summary = f"the dominant labeled speaker is {speaker_summaries[0]}"
    else:
        dominant_summary = "the dominant labeled speakers are " + " and ".join(
            speaker_summaries
        )

    return f"Speaker context: {dominant_summary} across this transcript."
