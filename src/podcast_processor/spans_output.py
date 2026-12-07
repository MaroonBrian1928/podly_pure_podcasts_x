"""Pydantic schemas and helpers for spans-mode (whole-episode / one-shot) ad detection."""

from __future__ import annotations

import json
import logging

from pydantic import BaseModel, Field, ValidationError


class OneShotAdSegment(BaseModel):
    """A single ad segment with precise timestamps."""

    start_time: float = Field(description="Exact start time in seconds")
    end_time: float = Field(description="Exact end time in seconds")
    confidence: float = Field(
        ge=0.0, le=1.0, description="Confidence score from 0.0 to 1.0"
    )
    ad_type: str | None = Field(
        default=None,
        description="Type of ad: 'sponsor', 'house_ad', 'transition'",
    )
    reason: str | None = Field(
        default=None,
        description="Brief explanation for why this segment is classified as an ad",
    )


class OneShotResponse(BaseModel):
    """Complete response for one-shot ad detection."""

    ad_segments: list[OneShotAdSegment] = Field(
        default_factory=list,
        description="List of detected ad segments with timestamps and confidence",
    )


def parse_spans_response(
    response: str,
    *,
    logger: logging.Logger | None = None,
) -> list[OneShotAdSegment]:
    """Parse an LLM JSON response into span ad segments.

    Tries strict ``OneShotResponse`` validation first, then falls back to raw JSON
    parsing that skips individual malformed segment items (matching live one-shot).
    """
    try:
        parsed = OneShotResponse.model_validate_json(response)
        return parsed.ad_segments
    except ValidationError:
        pass

    try:
        data = json.loads(response)
        if isinstance(data, dict) and "ad_segments" in data:
            raw_segments = data["ad_segments"]
            if not isinstance(raw_segments, list):
                raise ValueError("'ad_segments' must be a list")
            segments: list[OneShotAdSegment] = []
            for seg_data in raw_segments:
                try:
                    segments.append(OneShotAdSegment.model_validate(seg_data))
                except ValidationError as exc:
                    if logger is not None:
                        logger.warning("Skipping invalid segment in response: %s", exc)
            return segments
    except json.JSONDecodeError:
        pass

    raise ValueError("Failed to parse LLM response as JSON")


def deduplicate_spans(
    segments: list[OneShotAdSegment],
    *,
    logger: logging.Logger | None = None,
) -> list[OneShotAdSegment]:
    """Deduplicate overlapping ad spans from multi-chunk boundaries.

    Merges overlapping spans (``seg.start_time < last.end_time``), extending the
    end time and keeping the higher confidence score.
    """
    if not segments:
        return []

    sorted_segments = sorted(segments, key=lambda s: s.start_time)

    merged: list[OneShotAdSegment] = []
    for seg in sorted_segments:
        if not merged:
            merged.append(seg)
            continue

        last = merged[-1]
        if seg.start_time < last.end_time:
            merged[-1] = OneShotAdSegment(
                start_time=last.start_time,
                end_time=max(last.end_time, seg.end_time),
                confidence=max(last.confidence, seg.confidence),
                ad_type=last.ad_type or seg.ad_type,
                reason=last.reason or seg.reason,
            )
        else:
            merged.append(seg)

    if logger is not None and len(merged) < len(segments):
        logger.info("Deduplicated %s segments down to %s", len(segments), len(merged))

    return merged
