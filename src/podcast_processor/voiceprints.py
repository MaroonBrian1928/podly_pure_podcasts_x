"""Speaker voiceprint normalization, embedding-space mapping, and matching."""

from __future__ import annotations

import base64
import logging
import math
import os
import struct
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from sqlalchemy import String, cast, inspect
from sqlalchemy.orm import joinedload

CANONICAL_WESPEAKER_SPACE = "wespeaker-resnet34-lm"

DEFAULT_AUTO_THRESHOLD = 0.80
DEFAULT_REVIEW_THRESHOLD = 0.60
DEFAULT_MIN_MARGIN = 0.10
DEFAULT_UNKNOWN_GROUP_THRESHOLD = 0.80
DEFAULT_UNKNOWN_GROUP_CENTROID_FLOOR = 0.75

# "held": a human reset the row; it needs a name and is never auto-matched or grouped.
VALID_MATCH_STATUSES = frozenset({"auto", "verified", "review", "unknown", "held"})
VALID_SOURCES = frozenset({"server", "backfill"})


def _read_env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError:
        return default
    return value if math.isfinite(value) else default


@dataclass(frozen=True)
class VoiceprintMatchConfig:
    auto_threshold: float = DEFAULT_AUTO_THRESHOLD
    review_threshold: float = DEFAULT_REVIEW_THRESHOLD
    min_margin: float = DEFAULT_MIN_MARGIN

    @classmethod
    def from_env(cls) -> VoiceprintMatchConfig:
        return cls(
            auto_threshold=_read_env_float(
                "VOICEPRINT_AUTO_THRESHOLD", DEFAULT_AUTO_THRESHOLD
            ),
            review_threshold=_read_env_float(
                "VOICEPRINT_REVIEW_THRESHOLD", DEFAULT_REVIEW_THRESHOLD
            ),
            min_margin=_read_env_float("VOICEPRINT_MIN_MARGIN", DEFAULT_MIN_MARGIN),
        )


@dataclass(frozen=True)
class GalleryVector:
    voiceprint_id: int
    identity_id: int
    space: str
    dim: int
    vector: tuple[float, ...]


@dataclass(frozen=True)
class MatchCandidate:
    voiceprint_id: int
    post_id: int
    speaker_label: str
    space: str
    dim: int
    vector: tuple[float, ...]
    created_at: str | None = None


@dataclass(frozen=True)
class MatchDecision:
    voiceprint_id: int
    identity_id: int | None
    match_score: float | None
    match_status: str
    # What the ids referred to when read; the writer skips the update if that
    # changed.
    post_id: int | None = None
    speaker_label: str | None = None
    identity_name: str | None = None
    # The stored text, which the writer compares as is.
    created_at: str | None = None


@dataclass(frozen=True)
class UnknownClusterNode:
    voiceprint_id: int
    post_id: int
    speaker_label: str
    space: str
    dim: int
    vector: tuple[float, ...]


@dataclass(frozen=True)
class UnknownVoiceGroup:
    group_number: int
    space: str
    voiceprint_ids: tuple[int, ...]
    post_ids: tuple[int, ...]


@dataclass(frozen=True)
class ClipCandidate:
    original_start: float
    original_end: float
    processed_start: float
    processed_end: float
    duration_seconds: float
    text: str


def feed_voiceprints_enabled(feed: Any, global_default: bool) -> bool:
    """Whether a show collects voiceprints: its own setting, else the global one."""
    override = getattr(feed, "voiceprints_enabled", None)
    return global_default if override is None else bool(override)


def default_unknown_group_threshold() -> float:
    return _read_env_float(
        "VOICEPRINT_UNKNOWN_GROUP_THRESHOLD", DEFAULT_UNKNOWN_GROUP_THRESHOLD
    )


def default_unknown_group_centroid_floor() -> float:
    return _read_env_float(
        "VOICEPRINT_UNKNOWN_GROUP_CENTROID_FLOOR",
        DEFAULT_UNKNOWN_GROUP_CENTROID_FLOOR,
    )


def _unit_vector(vector: Sequence[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vector))
    if norm <= 0.0 or not math.isfinite(norm):
        return [0.0] * len(vector)
    return [x / norm for x in vector]


def group_unknown_voiceprints(
    nodes: Sequence[UnknownClusterNode],
    threshold: float = DEFAULT_UNKNOWN_GROUP_THRESHOLD,
    centroid_floor: float | None = None,
) -> list[UnknownVoiceGroup]:
    """Group unknown voiceprints, strongest pairs first.

    Pairs at cosine >= ``threshold`` are merged in descending cosine order
    (ties by ascending voiceprint ids), and a merge is refused when the two
    components share an episode (two labels of one episode are different
    people) or when their centroids' cosine is below ``centroid_floor``.
    Comparisons only occur within the same ``(space, dim)``.
    """
    if not nodes:
        return []
    floor = (
        default_unknown_group_centroid_floor()
        if centroid_floor is None
        else centroid_floor
    )

    ordered = sorted(nodes, key=lambda n: n.voiceprint_id)
    count = len(ordered)
    parent = list(range(count))
    members: dict[int, list[int]] = {idx: [idx] for idx in range(count)}
    posts: dict[int, set[int]] = {idx: {ordered[idx].post_id} for idx in range(count)}
    units = [_unit_vector(node.vector) for node in ordered]
    sums: dict[int, list[float]] = {idx: list(units[idx]) for idx in range(count)}

    def find(idx: int) -> int:
        while parent[idx] != idx:
            parent[idx] = parent[parent[idx]]
            idx = parent[idx]
        return idx

    by_space_dim: dict[tuple[str, int], list[int]] = defaultdict(list)
    for idx, node in enumerate(ordered):
        by_space_dim[(node.space, node.dim)].append(idx)

    for indices in by_space_dim.values():
        pairs: list[tuple[float, int, int]] = []
        n = len(indices)
        for pos_a in range(n):
            idx_a = indices[pos_a]
            vec_a = ordered[idx_a].vector
            for pos_b in range(pos_a + 1, n):
                idx_b = indices[pos_b]
                score = cosine_similarity(vec_a, ordered[idx_b].vector)
                if score >= threshold:
                    pairs.append((score, idx_a, idx_b))
        # Indices follow ascending voiceprint id, so index order is id order.
        pairs.sort(key=lambda p: (-p[0], p[1], p[2]))
        for _, idx_a, idx_b in pairs:
            ra, rb = find(idx_a), find(idx_b)
            if ra == rb or posts[ra] & posts[rb]:
                continue
            if cosine_similarity(sums[ra], sums[rb]) < floor:
                continue
            keep, drop = min(ra, rb), max(ra, rb)
            parent[drop] = keep
            members[keep] = sorted(members[keep] + members.pop(drop))
            posts[keep] |= posts.pop(drop)
            del sums[drop]
            total = [0.0] * len(units[keep])
            for member in members[keep]:
                for pos, value in enumerate(units[member]):
                    total[pos] += value
            sums[keep] = total

    groups: list[UnknownVoiceGroup] = []
    for root, indices in members.items():
        members_sorted = [ordered[i] for i in indices]
        vp_ids = tuple(m.voiceprint_id for m in members_sorted)
        groups.append(
            UnknownVoiceGroup(
                group_number=vp_ids[0],
                space=members_sorted[0].space,
                voiceprint_ids=vp_ids,
                post_ids=tuple(sorted(posts[root])),
            )
        )

    groups.sort(
        key=lambda g: (-len(g.post_ids), -len(g.voiceprint_ids), g.group_number)
    )
    return groups


def _merge_overlapping_windows(
    windows: Sequence[tuple[float, float]],
) -> list[tuple[float, float]]:
    valid = sorted(
        ((float(s), float(e)) for s, e in windows if float(e) > float(s)),
        key=lambda item: item[0],
    )
    if not valid:
        return []
    merged: list[tuple[float, float]] = [valid[0]]
    for start, end in valid[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def map_original_range_to_processed(
    start_sec: float,
    end_sec: float,
    removed_windows: Sequence[tuple[float, float]],
) -> tuple[float, float] | None:
    """Map an original transcript span to processed audio time by subtracting removed ads."""
    if end_sec <= start_sec:
        return None
    from app.routes.post_stats_utils import (
        map_time_to_edited_timeline,
        subtract_removed_windows,
    )

    merged_removed = _merge_overlapping_windows(removed_windows)
    retained = subtract_removed_windows((start_sec, end_sec), merged_removed)
    if not retained:
        return None
    best_start, best_end = max(retained, key=lambda item: item[1] - item[0])
    edited_start = map_time_to_edited_timeline(best_start, merged_removed)
    edited_end = map_time_to_edited_timeline(best_end, merged_removed)
    if edited_end <= edited_start:
        return None
    return (round(edited_start, 3), round(edited_end, 3))


def select_speaker_clips(
    segments: Sequence[Any],
    speaker_label: str,
    ad_segment_ids: set[int],
    removed_windows: Sequence[tuple[float, float]],
    *,
    max_clips: int = 3,
    target_min_sec: float = 6.0,
    target_max_sec: float = 10.0,
) -> list[ClipCandidate]:
    """Select up to ``max_clips`` non-ad clips (~6-10s) for a speaker in processed audio."""
    target_label = speaker_label.strip()
    if not target_label or max_clips <= 0:
        return []

    ordered = sorted(
        segments,
        key=lambda seg: (
            float(getattr(seg, "start_time", 0.0) or 0.0),
            int(getattr(seg, "sequence_num", 0) or 0),
        ),
    )

    # Coalesce adjacent non-ad turns by the target speaker into ~6-10s windows.
    spans: list[tuple[float, float, str]] = []
    cur_start: float | None = None
    cur_end: float | None = None
    cur_texts: list[str] = []

    def flush_span() -> None:
        nonlocal cur_start, cur_end, cur_texts
        if cur_start is not None and cur_end is not None and cur_texts:
            spans.append((cur_start, cur_end, " ".join(cur_texts)))
        cur_start = None
        cur_end = None
        cur_texts = []

    for seg in ordered:
        seg_id = getattr(seg, "id", None)
        seg_label_raw = getattr(seg, "speaker_label", None)
        seg_label = seg_label_raw.strip() if isinstance(seg_label_raw, str) else ""
        text = str(getattr(seg, "text", "") or "").strip()
        start = float(getattr(seg, "start_time", 0.0) or 0.0)
        end = float(getattr(seg, "end_time", 0.0) or 0.0)

        is_target = (
            seg_label == target_label
            and (seg_id is None or int(seg_id) not in ad_segment_ids)
            and bool(text)
            and end > start
        )
        if not is_target:
            flush_span()
            continue

        if cur_start is None:
            cur_start, cur_end, cur_texts = start, end, [text]
            if (end - start) >= target_max_sec:
                flush_span()
            continue

        assert cur_end is not None
        gap = start - cur_end
        projected_len = end - cur_start
        if gap <= 1.5 and (
            (cur_end - cur_start) < target_min_sec or projected_len <= target_max_sec
        ):
            next_end = max(cur_end, end)
            cur_end = next_end
            cur_texts.append(text)
            if (next_end - cur_start) >= target_max_sec:
                flush_span()
        else:
            flush_span()
            cur_start, cur_end, cur_texts = start, end, [text]
            if (end - start) >= target_max_sec:
                flush_span()

    flush_span()

    candidates: list[ClipCandidate] = []
    for orig_start, orig_end, text in spans:
        mapped = map_original_range_to_processed(orig_start, orig_end, removed_windows)
        if mapped is None:
            continue
        proc_start, proc_end = mapped
        raw_duration = proc_end - proc_start
        if raw_duration < 0.5:
            continue
        clipped_end = round(min(proc_end, proc_start + target_max_sec), 3)
        duration = round(clipped_end - proc_start, 2)
        candidates.append(
            ClipCandidate(
                original_start=round(orig_start, 3),
                original_end=round(orig_end, 3),
                processed_start=proc_start,
                processed_end=clipped_end,
                duration_seconds=duration,
                text=text,
            )
        )

    target_mid = (target_min_sec + target_max_sec) / 2.0

    def rank_key(clip: ClipCandidate) -> tuple[int, float, float]:
        in_sweet_spot = target_min_sec <= clip.duration_seconds <= target_max_sec
        if in_sweet_spot:
            return (0, abs(clip.duration_seconds - target_mid), -clip.duration_seconds)
        return (1, -clip.duration_seconds, clip.original_start)

    candidates.sort(key=rank_key)
    return candidates[:max_clips]


def canonical_space(model: str) -> str:
    """Map an embedding model identifier to its canonical vector space.

    All WeSpeaker ResNet34-LM variants (pyannote 3.1, community-1, speakrs,
    pyannote/wespeaker-voxceleb-resnet34-LM, etc.) share the same vector space
    and map to ``wespeaker-resnet34-lm``. Unknown models map to themselves.
    """
    cleaned = model.strip()
    lowered = cleaned.lower()
    if lowered == CANONICAL_WESPEAKER_SPACE:
        return CANONICAL_WESPEAKER_SPACE
    if "wespeaker" in lowered and "resnet34" in lowered:
        return CANONICAL_WESPEAKER_SPACE
    if "speaker-diarization-3.1" in lowered:
        return CANONICAL_WESPEAKER_SPACE
    if "community-1" in lowered and (
        "pyannote" in lowered
        or "speaker-diarization" in lowered
        or lowered == "community-1"
    ):
        return CANONICAL_WESPEAKER_SPACE
    if (
        "avencera-speakrs-models" in lowered
        or lowered == "speakrs"
        or lowered.startswith("speakrs:")
    ):
        return CANONICAL_WESPEAKER_SPACE
    return cleaned


def normalize_embedding(values: Sequence[Any]) -> tuple[float, ...]:
    """Validate and L2-normalise a raw embedding vector."""
    if not isinstance(values, (list, tuple)) or not values:
        raise ValueError("embedding must be a non-empty list of finite numbers")

    floats: list[float] = []
    sum_sq = 0.0
    for item in values:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise ValueError("embedding elements must be real numbers")
        val = float(item)
        if not math.isfinite(val):
            raise ValueError("embedding elements must be finite")
        floats.append(val)
        sum_sq += val * val

    norm = math.sqrt(sum_sq)
    if not math.isfinite(norm) or norm <= 0.0:
        raise ValueError("embedding must have positive finite L2 norm")

    return tuple(val / norm for val in floats)


def pack_embedding(values: Sequence[Any]) -> tuple[bytes, int]:
    """L2-normalise and pack a vector as float32 little-endian bytes."""
    unit = normalize_embedding(values)
    dim = len(unit)
    blob = struct.pack(f"<{dim}f", *unit)
    return blob, dim


def encode_embedding_b64(values: Sequence[Any]) -> tuple[str, int]:
    """L2-normalise, pack as float32 LE, and base64-encode for writer RPC."""
    blob, dim = pack_embedding(values)
    return base64.b64encode(blob).decode("ascii"), dim


def unpack_embedding(blob: bytes | memoryview, dim: int) -> tuple[float, ...]:
    """Unpack float32 little-endian bytes into a float tuple."""
    if dim <= 0:
        raise ValueError(f"dim must be positive, got {dim}")
    raw = bytes(blob)
    expected_len = dim * 4
    if len(raw) != expected_len:
        raise ValueError(
            f"embedding byte length {len(raw)} does not match dim {dim} ({expected_len} bytes)"
        )
    return struct.unpack(f"<{dim}f", raw)


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """Cosine similarity between two equal-length vectors, clamped to [-1, 1]."""
    if len(a) != len(b) or not a:
        raise ValueError("vectors must be non-empty and of equal length")
    dot = 0.0
    norm_a_sq = 0.0
    norm_b_sq = 0.0
    for x, y in zip(a, b, strict=True):
        dot += x * y
        norm_a_sq += x * x
        norm_b_sq += y * y
    denom = math.sqrt(norm_a_sq) * math.sqrt(norm_b_sq)
    if denom <= 0.0 or not math.isfinite(denom):
        return -1.0
    cos = dot / denom
    if cos > 1.0:
        return 1.0
    if cos < -1.0:
        return -1.0
    return cos


def score_against_identity(
    query: Sequence[float],
    identity_vectors: Sequence[Sequence[float]],
) -> float:
    """Score a voiceprint against an identity's reference vectors.

    Returns ``max(cosine(query, centroid), mean(top-3 cosines to individual vectors))``.
    """
    if not identity_vectors:
        raise ValueError("identity_vectors must be non-empty")

    dim = len(query)
    centroid_sum = [0.0] * dim
    individual_cosines: list[float] = []
    for vec in identity_vectors:
        individual_cosines.append(cosine_similarity(query, vec))
        for idx, value in enumerate(vec):
            centroid_sum[idx] += value

    centroid_norm_sq = sum(val * val for val in centroid_sum)
    if centroid_norm_sq > 0.0 and math.isfinite(centroid_norm_sq):
        centroid_cos = cosine_similarity(query, centroid_sum)
    else:
        centroid_cos = -1.0

    individual_cosines.sort(reverse=True)
    top_k = individual_cosines[:3]
    top3_mean = sum(top_k) / len(top_k)
    return max(centroid_cos, top3_mean)


def match_single_voiceprint(
    candidate: MatchCandidate,
    gallery: Sequence[GalleryVector],
    config: VoiceprintMatchConfig | None = None,
    rejected_identity_ids: set[int] | None = None,
) -> MatchDecision:
    """Score a single voiceprint against a reference gallery in the same space."""
    cfg = config or VoiceprintMatchConfig()

    vectors_by_identity: dict[int, list[tuple[float, ...]]] = defaultdict(list)
    for item in gallery:
        if item.voiceprint_id == candidate.voiceprint_id:
            continue
        if item.space != candidate.space or item.dim != candidate.dim:
            continue
        if rejected_identity_ids and item.identity_id in rejected_identity_ids:
            continue
        vectors_by_identity[item.identity_id].append(item.vector)

    if not vectors_by_identity:
        return MatchDecision(
            voiceprint_id=candidate.voiceprint_id,
            identity_id=None,
            match_score=None,
            match_status="unknown",
        )

    scored: list[tuple[int, float]] = [
        (identity_id, score_against_identity(candidate.vector, vecs))
        for identity_id, vecs in vectors_by_identity.items()
    ]
    scored.sort(key=lambda pair: (-pair[1], pair[0]))

    best_id, best_score = scored[0]
    second_score = scored[1][1] if len(scored) >= 2 else None

    if best_score >= cfg.auto_threshold and (
        second_score is None or (best_score - second_score) >= cfg.min_margin
    ):
        return MatchDecision(
            voiceprint_id=candidate.voiceprint_id,
            identity_id=best_id,
            match_score=best_score,
            match_status="auto",
        )
    if best_score >= cfg.review_threshold:
        return MatchDecision(
            voiceprint_id=candidate.voiceprint_id,
            identity_id=best_id,
            match_score=best_score,
            match_status="review",
        )
    return MatchDecision(
        voiceprint_id=candidate.voiceprint_id,
        identity_id=None,
        match_score=best_score,
        match_status="unknown",
    )


def match_post_voiceprints(
    candidates: Sequence[MatchCandidate],
    gallery: Sequence[GalleryVector],
    *,
    existing_verified_in_post: Mapping[int, set[str]] | None = None,
    existing_auto_in_post: Mapping[int, list[tuple[str, float]]] | None = None,
    config: VoiceprintMatchConfig | None = None,
    rejected_by_voiceprint: Mapping[int, set[int]] | None = None,
) -> list[MatchDecision]:
    """Match all candidate voiceprints belonging to one post.

    Within a post at most one label holds an identity as verified or auto. A
    verified or already-stored auto label keeps it; among new claims the highest
    score wins (ties: lower voiceprint id) and every auto row of that label keeps
    it. Every other claim becomes ``review`` with the identity kept as the
    suggestion.
    """
    cfg = config or VoiceprintMatchConfig()
    decisions = [
        match_single_voiceprint(
            candidate,
            gallery,
            cfg,
            (rejected_by_voiceprint or {}).get(candidate.voiceprint_id),
        )
        for candidate in candidates
    ]

    verified_map = existing_verified_in_post or {}
    auto_map = existing_auto_in_post or {}

    auto_by_identity: dict[int, list[int]] = defaultdict(list)
    for idx, decision in enumerate(decisions):
        if decision.match_status == "auto" and decision.identity_id is not None:
            auto_by_identity[decision.identity_id].append(idx)

    for identity_id, cand_indices in auto_by_identity.items():
        held_labels = set(verified_map.get(identity_id, ())) | {
            label for label, _ in auto_map.get(identity_id, ())
        }
        winning_label: str | None = None
        eligible = [
            idx
            for idx in cand_indices
            if not (held_labels - {candidates[idx].speaker_label})
        ]
        if eligible:
            best = min(
                eligible,
                key=lambda i: (
                    -(decisions[i].match_score or 0.0),
                    candidates[i].voiceprint_id,
                ),
            )
            winning_label = candidates[best].speaker_label
        for idx in cand_indices:
            if candidates[idx].speaker_label == winning_label:
                continue
            decisions[idx] = MatchDecision(
                voiceprint_id=decisions[idx].voiceprint_id,
                identity_id=identity_id,
                match_score=decisions[idx].match_score,
                match_status="review",
            )

    return decisions


def _voiceprint_row_to_vector(row: Any) -> tuple[float, ...] | None:
    try:
        return unpack_embedding(row.embedding, int(row.dim))
    except Exception:  # noqa: BLE001
        return None


def _with_identity(model: Any) -> Any:
    """Loader option reading each row and its identity's name in one snapshot."""
    return joinedload(inspect(model).relationships["identity"].class_attribute)


def _load_match_rows(session: Any, model: Any) -> tuple[list[Any], dict[int, str]]:
    """Every voiceprint, and its ``created_at`` as stored, from one snapshot."""
    loaded = (
        session.query(model, cast(model.created_at, String))
        .options(_with_identity(model))
        .order_by(model.post_id, model.id)
        .populate_existing()
        .all()
    )
    rows = [row for row, _ in loaded]
    return rows, {int(row.id): created_at for row, created_at in loaded}


def _load_rejections(session: Any, model: Any) -> dict[int, set[int]]:
    rejected: dict[int, set[int]] = defaultdict(set)
    for row in session.query(model).all():
        rejected[int(row.voiceprint_id)].add(int(row.identity_id))
    return rejected


def _run_matching_for_rows(
    all_rows: Sequence[Any],
    target_ids: set[int],
    *,
    seed_auto: bool,
    config: VoiceprintMatchConfig | None = None,
    rejected_by_voiceprint: Mapping[int, set[int]] | None = None,
    created_at_by_id: Mapping[int, str] | None = None,
) -> tuple[list[MatchDecision], dict[str, int]]:
    """Compute match decisions for ``target_ids`` across posts."""
    cfg = config or VoiceprintMatchConfig.from_env()

    gallery: list[GalleryVector] = []
    verified_by_post: dict[int, dict[int, set[str]]] = defaultdict(
        lambda: defaultdict(set)
    )
    existing_auto_by_post: dict[int, dict[int, list[tuple[str, float]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    candidates_by_post: dict[int, list[MatchCandidate]] = defaultdict(list)
    identity_names = {
        int(row.identity_id): str(row.identity.name)
        for row in all_rows
        if row.identity_id is not None and row.identity is not None
    }

    for row in all_rows:
        vec = _voiceprint_row_to_vector(row)
        if vec is None:
            continue
        row_id = int(row.id)
        post_id = int(row.post_id)
        status = row.match_status
        identity_id = row.identity_id

        if status == "held":
            continue
        if row_id in target_ids:
            if status == "verified":
                continue
            candidates_by_post[post_id].append(
                MatchCandidate(
                    voiceprint_id=row_id,
                    post_id=post_id,
                    speaker_label=str(row.speaker_label),
                    space=str(row.space),
                    dim=int(row.dim),
                    vector=vec,
                    created_at=(created_at_by_id or {}).get(row_id),
                )
            )
            continue

        if identity_id is not None and status == "verified":
            gallery.append(
                GalleryVector(
                    voiceprint_id=row_id,
                    identity_id=int(identity_id),
                    space=str(row.space),
                    dim=int(row.dim),
                    vector=vec,
                )
            )
            verified_by_post[post_id][int(identity_id)].add(str(row.speaker_label))
        elif seed_auto and identity_id is not None and status == "auto":
            gallery.append(
                GalleryVector(
                    voiceprint_id=row_id,
                    identity_id=int(identity_id),
                    space=str(row.space),
                    dim=int(row.dim),
                    vector=vec,
                )
            )
            existing_auto_by_post[post_id][int(identity_id)].append(
                (
                    str(row.speaker_label),
                    float(row.match_score) if row.match_score is not None else 0.0,
                )
            )

    all_decisions: list[MatchDecision] = []
    counts = {"matched": 0, "auto": 0, "review": 0, "unknown": 0}

    for post_id in sorted(candidates_by_post.keys()):
        post_candidates = candidates_by_post[post_id]
        post_decisions = match_post_voiceprints(
            post_candidates,
            gallery,
            existing_verified_in_post=verified_by_post.get(post_id),
            existing_auto_in_post=existing_auto_by_post.get(post_id),
            config=cfg,
            rejected_by_voiceprint=rejected_by_voiceprint,
        )
        for cand, decision in zip(post_candidates, post_decisions, strict=True):
            all_decisions.append(
                replace(
                    decision,
                    post_id=cand.post_id,
                    speaker_label=cand.speaker_label,
                    identity_name=(
                        identity_names.get(decision.identity_id)
                        if decision.identity_id is not None
                        else None
                    ),
                    created_at=cand.created_at,
                )
            )
            counts["matched"] += 1
            if decision.match_status in counts:
                counts[decision.match_status] += 1
            if decision.match_status == "auto" and decision.identity_id is not None:
                gallery.append(
                    GalleryVector(
                        voiceprint_id=cand.voiceprint_id,
                        identity_id=decision.identity_id,
                        space=cand.space,
                        dim=cand.dim,
                        vector=cand.vector,
                    )
                )

    return all_decisions, counts


def _persist_match_decisions(decisions: Sequence[MatchDecision]) -> int:
    if not decisions:
        return 0
    from app.writer.client import writer_client

    updated_total = 0
    batch_size = 500
    for start in range(0, len(decisions), batch_size):
        batch = decisions[start : start + batch_size]
        payload = [
            {
                "id": d.voiceprint_id,
                "identity_id": d.identity_id,
                "match_score": d.match_score,
                "match_status": d.match_status,
                "expected_post_id": d.post_id,
                "expected_speaker_label": d.speaker_label,
                "expected_identity_name": d.identity_name,
                "expected_created_at": d.created_at,
            }
            for d in batch
        ]
        res = writer_client.action(
            "update_voiceprint_matches",
            {"updates": payload},
            wait=True,
        )
        if not res or not res.success:
            raise RuntimeError(
                getattr(res, "error", "Failed to persist voiceprint match decisions")
            )
        updated_total += int((res.data or {}).get("updated") or 0)
    return updated_total


def _try_rust_match(
    *,
    post_id: int | None,
    rematch_all: bool,
    only_unassigned: bool,
    config: VoiceprintMatchConfig | None,
) -> dict[str, int] | None:
    from pathlib import Path

    from app.extensions import db
    from shared.rust_sidecar import try_match_voiceprints

    database = db.engine.url.database
    if not database or database == ":memory:":
        return None
    cfg = config or VoiceprintMatchConfig.from_env()
    payload = try_match_voiceprints(
        db_path=Path(database),
        post_id=post_id,
        rematch_all=rematch_all,
        only_unassigned=only_unassigned,
        auto_threshold=cfg.auto_threshold,
        review_threshold=cfg.review_threshold,
        min_margin=cfg.min_margin,
    )
    if payload is None:
        return None
    decisions = [
        MatchDecision(
            voiceprint_id=int(row["id"]),
            identity_id=row["identity_id"],
            match_score=row["match_score"],
            match_status=row["match_status"],
            post_id=int(row["post_id"]),
            speaker_label=row["speaker_label"],
            identity_name=row["identity_name"],
            created_at=row["created_at"],
        )
        for row in payload["decisions"]
    ]
    counts = {
        key: int(payload["counts"][key])
        for key in ("matched", "auto", "review", "unknown")
    }
    counts["updated"] = _persist_match_decisions(decisions)
    return counts


def run_matching_for_post(
    post_id: int,
    *,
    rematch_all: bool = False,
    config: VoiceprintMatchConfig | None = None,
    logger: logging.Logger | None = None,
) -> dict[str, int]:
    """Run voiceprint matching for one post and persist decisions via writer."""
    from app.extensions import db
    from app.models import SpeakerVoiceprint, SpeakerVoiceprintRejection

    rust_counts = _try_rust_match(
        post_id=post_id,
        rematch_all=rematch_all,
        only_unassigned=False,
        config=config,
    )
    if rust_counts is not None:
        return rust_counts

    all_rows, created_at_by_id = _load_match_rows(db.session, SpeakerVoiceprint)
    target_ids = {
        int(row.id)
        for row in all_rows
        if int(row.post_id) == int(post_id)
        and (
            row.match_status != "verified"
            if rematch_all
            else row.match_status not in ("verified", "auto")
        )
        and row.match_status != "held"
    }
    if not target_ids:
        return {"matched": 0, "auto": 0, "review": 0, "unknown": 0, "updated": 0}

    decisions, counts = _run_matching_for_rows(
        all_rows,
        target_ids,
        seed_auto=True,
        config=config,
        rejected_by_voiceprint=_load_rejections(db.session, SpeakerVoiceprintRejection),
        created_at_by_id=created_at_by_id,
    )
    updated = _persist_match_decisions(decisions)
    counts["updated"] = updated
    if logger is not None:
        logger.info(
            "[VOICEPRINTS] Matched post %s: auto=%d review=%d unknown=%d",
            post_id,
            counts["auto"],
            counts["review"],
            counts["unknown"],
        )
    return counts


def run_matching_all(
    *,
    rematch_all: bool = False,
    only_unassigned: bool = False,
    config: VoiceprintMatchConfig | None = None,
    logger: logging.Logger | None = None,
) -> dict[str, int]:
    """Run voiceprint matching across all eligible voiceprints.

    When ``only_unassigned=True`` (used after backfill import), only rows with
    ``identity_id is None`` are matched so imported ``review`` suggestions are
    preserved intact. When ``rematch_all=False`` and ``only_unassigned=False``,
    existing ``review`` suggestions with an ``identity_id`` are only updated if
    promoted to ``auto`` (never demoted to ``unknown``).
    """
    from app.extensions import db
    from app.models import SpeakerVoiceprint, SpeakerVoiceprintRejection

    rust_counts = _try_rust_match(
        post_id=None,
        rematch_all=rematch_all,
        only_unassigned=only_unassigned,
        config=config,
    )
    if rust_counts is not None:
        return rust_counts

    all_rows, created_at_by_id = _load_match_rows(db.session, SpeakerVoiceprint)
    if rematch_all:
        target_ids = {
            int(row.id)
            for row in all_rows
            if row.match_status not in ("verified", "held")
        }
    elif only_unassigned:
        target_ids = {
            int(row.id)
            for row in all_rows
            if row.identity_id is None and row.match_status != "held"
        }
    else:
        target_ids = {
            int(row.id)
            for row in all_rows
            if row.match_status not in ("verified", "auto", "held")
        }
    if not target_ids:
        return {"matched": 0, "auto": 0, "review": 0, "unknown": 0, "updated": 0}

    preserved_review_ids = (
        {
            int(row.id)
            for row in all_rows
            if row.match_status == "review" and row.identity_id is not None
        }
        if not rematch_all
        else set()
    )

    decisions, counts = _run_matching_for_rows(
        all_rows,
        target_ids,
        seed_auto=not rematch_all,
        config=config,
        rejected_by_voiceprint=_load_rejections(db.session, SpeakerVoiceprintRejection),
        created_at_by_id=created_at_by_id,
    )
    if preserved_review_ids:
        filtered: list[MatchDecision] = []
        counts = {"matched": 0, "auto": 0, "review": 0, "unknown": 0}
        for decision in decisions:
            if (
                decision.voiceprint_id in preserved_review_ids
                and decision.match_status != "auto"
            ):
                continue
            filtered.append(decision)
            counts["matched"] += 1
            if decision.match_status in counts:
                counts[decision.match_status] += 1
        decisions = filtered

    updated = _persist_match_decisions(decisions)
    counts["updated"] = updated
    if logger is not None:
        logger.info(
            "[VOICEPRINTS] Matched %d voiceprints (rematch_all=%s): auto=%d review=%d unknown=%d",
            counts["matched"],
            rematch_all,
            counts["auto"],
            counts["review"],
            counts["unknown"],
        )
    return counts


def persist_and_match_server_voiceprints(
    *,
    post_id: int,
    model: str,
    embeddings: Mapping[str, Sequence[float]],
    logger: logging.Logger | None = None,
    config: VoiceprintMatchConfig | None = None,
) -> dict[str, Any]:
    """Persist server-provided speaker embeddings for a post and match them."""
    from app.writer.client import writer_client

    cleaned_model = model.strip()
    if not cleaned_model:
        raise ValueError("speaker embedding model must be a non-empty string")
    space = canonical_space(cleaned_model)

    serialized: list[dict[str, Any]] = []
    for raw_label, raw_vector in embeddings.items():
        label = str(raw_label).strip()
        if not label:
            continue
        try:
            embedding_b64, dim = encode_embedding_b64(raw_vector)
        except ValueError as exc:
            if logger is not None:
                logger.debug(
                    "[VOICEPRINTS] Skipping malformed embedding for post %s label %r: %s",
                    post_id,
                    label,
                    exc,
                )
            continue
        serialized.append(
            {
                "speaker_label": label,
                "dim": dim,
                "embedding_b64": embedding_b64,
                "clean_seconds": None,
            }
        )

    if not serialized:
        return {"replaced": 0, "matched": 0, "auto": 0, "review": 0, "unknown": 0}

    res = writer_client.action(
        "replace_server_voiceprints",
        {
            "post_id": int(post_id),
            "model": cleaned_model,
            "space": space,
            "voiceprints": serialized,
        },
        wait=True,
    )
    if not res or not res.success:
        raise RuntimeError(
            getattr(res, "error", "Failed to persist server voiceprints")
        )
    replaced = int((res.data or {}).get("replaced") or 0)
    match_counts = run_matching_for_post(
        post_id=int(post_id),
        rematch_all=False,
        config=config,
        logger=logger,
    )
    return {"replaced": replaced, **match_counts}
