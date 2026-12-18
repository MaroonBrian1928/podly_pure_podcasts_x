"""Ad categories the classifier assigns, and whether each is cut.

Sponsors are always cut. Cross-promos (other shows' trailers and promos) and
self-promos (the show's own plugs and credits) follow a global setting that a
feed can override.
"""

from __future__ import annotations

from typing import Any, Literal

AdCategory = Literal["sponsor", "cross_promo", "self_promo"]
PromoAction = Literal["cut", "keep"]
AD_CATEGORIES: tuple[AdCategory, ...] = ("sponsor", "cross_promo", "self_promo")
PROMO_ACTIONS: tuple[PromoAction, ...] = ("cut", "keep")
FEED_HINT_MAX_CHARS = 500
# Identification label for a promo the classifier found but settings keep.
# Later steps read it so they don't cut those lines.
KEPT_PROMO_LABEL = "kept_promo"
# Cut fragments shorter than this, left after subtracting kept promos, are
# dropped rather than producing audible micro-cuts.
MIN_CUT_PIECE_MS = 1000


def normalize_category(value: Any) -> AdCategory:
    """Map a model-supplied category onto a known one; unknown means sponsor."""
    text = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    if text in ("cross_promo", "crosspromo", "cross_promotion"):
        return "cross_promo"
    if text in ("self_promo", "selfpromo", "self_promotion"):
        return "self_promo"
    return "sponsor"


def resolve_promo_action(
    category: AdCategory,
    *,
    feed_override: str | None,
    global_default: str,
) -> PromoAction:
    """Whether a segment of ``category`` is cut."""
    if category == "sponsor":
        return "cut"
    if feed_override in PROMO_ACTIONS:
        return feed_override  # type: ignore[return-value]
    return "keep" if global_default == "keep" else "cut"


def merge_time_windows(
    windows: list[tuple[float, float]],
) -> list[tuple[float, float]]:
    """Sort windows and join any that overlap or touch."""
    merged: list[tuple[float, float]] = []
    for start, end in sorted(w for w in windows if w[1] > w[0]):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def subtract_kept_windows(
    cut_windows_ms: list[tuple[int, int]],
    kept_windows: list[tuple[float, float]],
) -> list[tuple[int, int]]:
    """Remove kept-promo time (seconds) from final cut windows (milliseconds).

    Merging nearby ads, extending the last ad to the end and bridging over
    music all widen windows without marking the lines they cover, so a kept
    promo is protected here, after every widening step. Mirrors
    `subtract_kept_windows` in the Rust sidecar.
    """
    kept_ms = [
        (int(start * 1000), int(end * 1000))
        for start, end in merge_time_windows(kept_windows)
    ]
    if not kept_ms:
        return cut_windows_ms
    result: list[tuple[int, int]] = []
    for start, end in cut_windows_ms:
        pieces = [(start, end)]
        for kept_start, kept_end in kept_ms:
            next_pieces: list[tuple[int, int]] = []
            for piece_start, piece_end in pieces:
                if kept_end <= piece_start or kept_start >= piece_end:
                    next_pieces.append((piece_start, piece_end))
                    continue
                if kept_start > piece_start:
                    next_pieces.append((piece_start, kept_start))
                if kept_end < piece_end:
                    next_pieces.append((kept_end, piece_end))
            pieces = next_pieces
        result.extend(p for p in pieces if p[1] - p[0] >= MIN_CUT_PIECE_MS)
    return result
