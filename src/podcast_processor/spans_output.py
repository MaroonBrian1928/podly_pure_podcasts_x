"""Pydantic schemas and helpers for spans-mode (whole-episode / one-shot) ad detection."""

from __future__ import annotations

import logging
import math
import re

from pydantic import BaseModel, Field, ValidationError, model_validator

from podcast_processor.model_output import (
    _merge_duplicate_ad_segments,
    _truncate_after_balanced_root,
    has_complete_root_object,
    has_trailing_prediction_object,
)

_FENCE_RE = re.compile(r"```(?:[a-zA-Z0-9_-]+)?\s*(.*?)\s*```", re.DOTALL)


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

    @model_validator(mode="after")
    def validate_times(self) -> OneShotAdSegment:
        if not math.isfinite(self.start_time) or not math.isfinite(self.end_time):
            raise ValueError("Span timestamps must be finite")
        if self.end_time <= self.start_time:
            raise ValueError("Span end_time must be greater than start_time")
        if not math.isfinite(self.confidence):
            raise ValueError("Span confidence must be finite")
        return self


class OneShotResponse(BaseModel):
    """Complete response for one-shot ad detection."""

    ad_segments: list[OneShotAdSegment] = Field(
        description="List of detected ad segments with timestamps and confidence",
    )


def _extract_spans_json_candidate(response: str) -> str:
    """Extract a single balanced top-level JSON object from raw or fenced output."""
    text = response.strip()
    if not text:
        raise ValueError("Spans response was empty")

    fenced_blocks = _FENCE_RE.findall(text)
    if has_trailing_prediction_object(text):
        raise ValueError("Spans response holds more than one prediction object")
    candidate = fenced_blocks[0].strip() if len(fenced_blocks) == 1 else text

    if not has_complete_root_object(candidate):
        raise ValueError("Spans response is not a complete JSON object")
    start_idx = candidate.index("{")
    root = _truncate_after_balanced_root(candidate[start_idx:])
    return _merge_duplicate_ad_segments(root)


def parse_spans_response(
    response: str,
    *,
    logger: logging.Logger | None = None,
) -> list[OneShotAdSegment]:
    """Parse and strictly validate an LLM JSON response into span ad segments.

    Accepts raw JSON as well as replies wrapped in markdown code fences
    (e.g. ```` ```json ... ``` ````). Requires the ``ad_segments`` key and
    validates every item strictly so malformed replies raise ``ValueError``
    (triggering retries and ``had_parse_error`` tracking).
    """
    text = response.strip()
    if not text:
        raise ValueError("Spans response was empty")

    if (
        text.startswith("{")
        and text.endswith("}")
        and not has_trailing_prediction_object(text)
    ):
        direct_candidate = _merge_duplicate_ad_segments(text)
        try:
            return OneShotResponse.model_validate_json(direct_candidate).ad_segments
        except ValidationError as exc:
            if not any(err.get("type") == "json_invalid" for err in exc.errors()):
                if logger is not None:
                    logger.warning("Invalid spans response: %s", exc)
                raise ValueError(f"Invalid spans response: {exc}") from exc

    candidate = _extract_spans_json_candidate(text)
    try:
        return OneShotResponse.model_validate_json(candidate).ad_segments
    except ValidationError as exc:
        if logger is not None:
            logger.warning("Invalid spans response: %s", exc)
        raise ValueError(f"Invalid spans response: {exc}") from exc
