from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from podcast_processor.cue_detector import CueDetector
from podcast_processor.transcribe import Segment
from shared.audio_segment_utils import prompt_audio_marker_label

DEFAULT_SYSTEM_PROMPT_PATH = "src/system_prompt.txt"
DEFAULT_USER_PROMPT_TEMPLATE_PATH = "src/user_prompt.jinja"

SPEAKER_ROLES_EXPLANATION = (
    'After a speaker label, "regular" marks a voice heard on most of this '
    'show\'s recent episodes, and "ad-voice" marks a voice heard mostly in ads on earlier '
    "episodes. Regulars also read ads, so an ad read by a regular is still an ad. "
    "A voice without a tag may be a guest, a host who wasn't recognised, or a new "
    "ad voice. "
    "The tags are only hints: what is said decides."
)

_cue_detector = CueDetector()


@dataclass(frozen=True)
class PromptAudioMarker:
    start: float
    end: float
    label: str


def speaker_tag(speaker_label: str, speaker_roles: Mapping[str, str] | None) -> str:
    role = (speaker_roles or {}).get(speaker_label.strip())
    return f"[speaker={speaker_label} {role}]" if role else f"[speaker={speaker_label}]"


def _format_segment_prefix(
    segment: Segment, speaker_roles: Mapping[str, str] | None
) -> str:
    prefix = f"[{segment.start}]"
    if segment.speaker_label:
        prefix += speaker_tag(segment.speaker_label, speaker_roles)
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
    speaker_roles: Mapping[str, str] | None = None,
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
                f"{_format_segment_prefix(segment, speaker_roles)} "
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


def build_speaker_context_for_prompt(
    segments: list[Segment], speaker_roles: Mapping[str, str] | None = None
) -> str:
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

    context = f"Speaker context: {dominant_summary} across this transcript."
    if any(label in speaker_stats for label in speaker_roles or {}):
        context += f" {SPEAKER_ROLES_EXPLANATION}"
    return context
