"""Guess a speaker's real name from the transcripts they appear in.

The guess is a suggestion for the Voices review UI only: nothing is written.
Each episode is asked separately so disagreement stays visible. The model sees the opening minutes and the lines around the
target speaker's turns, with already-identified speakers shown by name, so
introductions ("I'm joined by ...", "thanks, Brad") can be attributed.
"""

from __future__ import annotations

import html
import json
import re
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from app.extensions import db
from app.models import Feed, Post, SpeakerIdentity, SpeakerVoiceprint, TranscriptSegment

MAX_EPISODES = 3
INTRO_SECONDS = 600.0
MAX_INTRO_LINES = 120
MAX_TARGET_TURNS = 40
MAX_EPISODE_CHARS = 18_000
MAX_DESCRIPTION_CHARS = 1_500
# Reasoning models spend part of this before answering.
GUESS_MAX_TOKENS = 2_000
_NAMED_STATUSES = ("verified", "auto")
_CONFIDENCES = ("high", "medium", "low")

GUESS_SYSTEM_PROMPT = (
    "You identify podcast speakers. You get an excerpt from one episode "
    "where an unknown voice appears. Each line is "
    "'[mm:ss] LABEL: text'. Lines from the voice to identify are marked "
    "'TARGET'; other speakers are shown by name when known. Work out the "
    "TARGET speaker's real name only from evidence: self-introductions, being "
    "addressed or introduced by name, sign-offs, or the episode description "
    "naming hosts or guests together with who is speaking. Do not guess from "
    "the show's reputation alone. If a name in the known-names list is the "
    "same person, use that exact spelling. Reply with only JSON: "
    '{"name": string or null, "confidence": "high" | "medium" | "low", '
    '"evidence": "short quote or reason"}. Use null when the excerpts do not '
    "establish a name."
)


@dataclass(frozen=True)
class EpisodeVote:
    episode: str
    name: str | None
    confidence: str
    evidence: str


@dataclass(frozen=True)
class NameGuess:
    name: str | None
    confidence: str
    evidence: str
    identity_id: int | None
    agreeing: int
    votes: list[EpisodeVote]


def _clock(seconds: float) -> str:
    total = max(0, int(seconds))
    return f"{total // 60:02d}:{total % 60:02d}"


def _plain_description(raw: str | None) -> str:
    text = html.unescape(re.sub(r"<[^>]+>", " ", raw or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:MAX_DESCRIPTION_CHARS]


def _selected_indices(
    segments: Sequence[TranscriptSegment], target_label: str
) -> list[int]:
    picked: set[int] = set()
    intro = [i for i, s in enumerate(segments) if float(s.start_time) < INTRO_SECONDS]
    picked.update(intro[:MAX_INTRO_LINES])

    turns = [i for i, s in enumerate(segments) if s.speaker_label == target_label]
    if len(turns) > MAX_TARGET_TURNS:
        step = len(turns) / MAX_TARGET_TURNS
        turns = [turns[int(k * step)] for k in range(MAX_TARGET_TURNS)]
    for i in turns:
        picked.update(j for j in (i - 1, i, i + 1) if 0 <= j < len(segments))
    return sorted(picked)


def render_episode_excerpt(
    segments: Sequence[TranscriptSegment],
    target_label: str,
    label_names: dict[str, str],
) -> str:
    """Transcript lines worth reading for the target, with gaps marked."""
    lines: list[str] = []
    previous = -1
    size = 0
    for i in _selected_indices(segments, target_label):
        seg = segments[i]
        if previous >= 0 and i != previous + 1:
            lines.append("…")
        previous = i
        label = seg.speaker_label or "UNLABELED"
        if label == target_label:
            who = f"TARGET {label}"
        elif label in label_names:
            who = f"{label} ({label_names[label]})"
        else:
            who = label
        line = f"[{_clock(float(seg.start_time))}] {who}: {seg.text.strip()}"
        size += len(line) + 1
        if size > MAX_EPISODE_CHARS:
            lines.append("…")
            break
        lines.append(line)
    return "\n".join(lines)


def _known_label_names(post_id: int, target_label: str) -> dict[str, str]:
    rows = (
        db.session.query(SpeakerVoiceprint.speaker_label, SpeakerIdentity.name)
        .join(SpeakerIdentity, SpeakerVoiceprint.identity_id == SpeakerIdentity.id)
        .filter(
            SpeakerVoiceprint.post_id == post_id,
            SpeakerVoiceprint.speaker_label != target_label,
            SpeakerVoiceprint.match_status.in_(_NAMED_STATUSES),
        )
        .all()
    )
    return {str(label): str(name) for label, name in rows}


@dataclass(frozen=True)
class EpisodeContext:
    episode: str
    text: str


def build_episode_contexts(voiceprint_ids: Sequence[int]) -> list[EpisodeContext]:
    """Prompt bodies for up to MAX_EPISODES of the voiceprints' episodes."""
    rows = (
        db.session.query(SpeakerVoiceprint, Post, Feed)
        .join(Post, SpeakerVoiceprint.post_id == Post.id)
        .join(Feed, Post.feed_id == Feed.id)
        .filter(SpeakerVoiceprint.id.in_(list(voiceprint_ids)))
        .all()
    )
    order = {int(vp_id): pos for pos, vp_id in enumerate(voiceprint_ids)}
    rows.sort(key=lambda row: order.get(int(row[0].id), len(order)))

    contexts: list[EpisodeContext] = []
    seen_posts: set[int] = set()
    for vp, post, feed in rows:
        if int(post.id) in seen_posts or len(contexts) >= MAX_EPISODES:
            continue
        seen_posts.add(int(post.id))
        segments = (
            db.session.query(TranscriptSegment)
            .filter(TranscriptSegment.post_id == post.id)
            .order_by(TranscriptSegment.sequence_num.asc())
            .all()
        )
        if not any(s.speaker_label == vp.speaker_label for s in segments):
            continue
        excerpt = render_episode_excerpt(
            segments,
            vp.speaker_label,
            _known_label_names(int(post.id), vp.speaker_label),
        )
        header = [
            f"Show: {feed.title}",
            f"Episode: {post.title}",
            f"Target speaker label in this episode: {vp.speaker_label}",
        ]
        description = _plain_description(post.description)
        if description:
            header.append(f"Episode description: {description}")
        contexts.append(
            EpisodeContext(
                episode=str(post.title),
                text="\n".join(header) + "\n\nTranscript excerpt:\n" + excerpt,
            )
        )
    return contexts


def parse_guess(content: str) -> dict[str, Any] | None:
    cleaned = re.sub(r"```(?:json)?", "", content or "")
    for candidate in re.findall(r"\{.*?\}", cleaned, re.DOTALL):
        try:
            parsed = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(parsed, dict) and "name" in parsed:
            return parsed
    return None


def _canonical_identity(name: str) -> SpeakerIdentity | None:
    wanted = name.casefold()
    for identity in db.session.query(SpeakerIdentity).all():
        if identity.name.casefold() == wanted:
            return identity
    return None


def _episode_vote(content: str, episode: str) -> EpisodeVote:
    parsed = parse_guess(content)
    if parsed is None:
        return EpisodeVote(episode, None, "low", "No usable answer from the model.")
    raw_name = parsed.get("name")
    name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
    confidence = str(parsed.get("confidence") or "low").lower()
    if confidence not in _CONFIDENCES:
        confidence = "low"
    return EpisodeVote(
        episode, name, confidence, str(parsed.get("evidence") or "").strip()
    )


def _combine(votes: list[EpisodeVote]) -> tuple[EpisodeVote | None, int, str]:
    """Most-named answer, how many episodes named it, and the combined confidence.

    Confidence is the weakest of the agreeing answers, and low unless every
    episode agrees: disagreement usually means the voice group mixes people.
    """
    counts: dict[str, list[EpisodeVote]] = {}
    for vote in votes:
        if vote.name:
            counts.setdefault(vote.name.casefold(), []).append(vote)
    if not counts:
        return None, 0, "low"
    winners = max(counts.values(), key=len)
    if len(winners) < len(votes):
        return winners[0], len(winners), "low"
    weakest = max(_CONFIDENCES.index(v.confidence) for v in winners)
    return winners[0], len(winners), _CONFIDENCES[weakest]


def guess_speaker_name(
    voiceprint_ids: Sequence[int],
    complete: Callable[[str, str], str],
) -> NameGuess | None:
    """Ask the model, once per episode, who the voice is.

    None when no episode has a transcript for the voice. ``complete(system,
    user)`` returns the model's text and must not touch the database: episodes
    are asked in parallel.
    """
    contexts = build_episode_contexts(voiceprint_ids)
    if not contexts:
        return None
    known = sorted(
        str(name) for (name,) in db.session.query(SpeakerIdentity.name).all()
    )
    known_line = ", ".join(known) if known else "(none yet)"

    def ask(context: EpisodeContext) -> EpisodeVote:
        content = complete(
            GUESS_SYSTEM_PROMPT, f"Known names: {known_line}\n\n{context.text}"
        )
        return _episode_vote(content, context.episode)

    with ThreadPoolExecutor(max_workers=len(contexts)) as pool:
        votes = list(pool.map(ask, contexts))

    winner, agreeing, confidence = _combine(votes)
    if winner is None or winner.name is None:
        evidence = next((v.evidence for v in votes if v.evidence), "")
        return NameGuess(None, "low", evidence, None, agreeing, votes)
    identity = _canonical_identity(winner.name)
    return NameGuess(
        identity.name if identity is not None else winner.name,
        confidence,
        winner.evidence,
        int(identity.id) if identity is not None else None,
        agreeing,
        votes,
    )
