"""Tests for guessing a voice's name from transcripts."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from flask import Flask

from app.extensions import db
from app.models import (
    Feed,
    Post,
    SpeakerIdentity,
    SpeakerVoiceprint,
    TranscriptSegment,
)
from app.routes import voices_routes
from app.voice_name_guess import (
    MAX_TARGET_TURNS,
    EpisodeVote,
    _combine,
    build_episode_contexts,
    guess_speaker_name,
    parse_guess,
    render_episode_excerpt,
)
from tests.test_voices_api import _make_voices_app


def _seg(seq: int, start: float, label: str | None, text: str) -> TranscriptSegment:
    return TranscriptSegment(
        post_id=1,
        sequence_num=seq,
        start_time=start,
        end_time=start + 5.0,
        text=text,
        speaker_label=label,
    )


def _voiceprint(post_id: int, label: str, **kwargs: Any) -> SpeakerVoiceprint:
    return SpeakerVoiceprint(
        post_id=post_id,
        speaker_label=label,
        model="m",
        space="s",
        dim=1,
        embedding=b"\x00\x00\x80?",
        source="server",
        **kwargs,
    )


def _seed(app: Flask) -> dict[str, int]:
    with app.app_context():
        db.create_all()
        feed = Feed(title="Tech Pod", rss_url="https://example.com/f.xml")
        db.session.add(feed)
        db.session.flush()
        post = Post(
            feed_id=feed.id,
            guid="g1",
            download_url="https://example.com/1.mp3",
            title="Ep. 1",
            description="<p>With <b>Will</b> &amp; Brad</p>",
        )
        db.session.add(post)
        db.session.flush()
        brad = SpeakerIdentity(name="Brad Shoemaker")
        db.session.add(brad)
        db.session.flush()
        rows = [
            (0, 0.0, "SPEAKER_00", "Welcome back, I'm here with Will."),
            (1, 5.0, "SPEAKER_01", "Thanks Brad, good to be here."),
            (2, 700.0, "SPEAKER_00", "Anyway."),
            (3, 705.0, "SPEAKER_02", "Ad read."),
            (4, 800.0, "SPEAKER_00", "So."),
            (5, 805.0, "SPEAKER_01", "Right."),
        ]
        for seq, start, label, text in rows:
            db.session.add(
                TranscriptSegment(
                    post_id=post.id,
                    sequence_num=seq,
                    start_time=start,
                    end_time=start + 5.0,
                    text=text,
                    speaker_label=label,
                )
            )
        known = _voiceprint(
            post.id, "SPEAKER_00", identity_id=brad.id, match_status="auto"
        )
        target = _voiceprint(post.id, "SPEAKER_01", match_status="unknown")
        db.session.add_all([known, target])
        db.session.commit()
        return {"target": int(target.id), "brad": int(brad.id)}


def test_excerpt_marks_target_names_known_speakers_and_gaps() -> None:
    segments = [
        _seg(0, 0.0, "SPEAKER_00", "Hi, I'm here with Will."),
        _seg(1, 700.0, "SPEAKER_02", "Unrelated."),
        _seg(2, 760.0, "SPEAKER_02", "Before."),
        _seg(3, 765.0, "SPEAKER_01", "Yes."),
    ]

    text = render_episode_excerpt(segments, "SPEAKER_01", {"SPEAKER_00": "Brad"})

    assert text.splitlines() == [
        "[00:00] SPEAKER_00 (Brad): Hi, I'm here with Will.",
        "…",
        "[12:40] SPEAKER_02: Before.",
        "[12:45] TARGET SPEAKER_01: Yes.",
    ]


def test_excerpt_samples_long_target_runs() -> None:
    segments = [_seg(i, 1000.0 + i * 10, "SPEAKER_01", f"line {i}") for i in range(400)]

    text = render_episode_excerpt(segments, "SPEAKER_01", {})

    target_lines = [ln for ln in text.splitlines() if "TARGET" in ln]
    assert MAX_TARGET_TURNS <= len(target_lines) <= 3 * MAX_TARGET_TURNS
    assert "line 0" in text


def test_parse_guess_accepts_fenced_json_and_rejects_noise() -> None:
    assert parse_guess('```json\n{"name": "Will", "confidence": "high"}\n```') == {
        "name": "Will",
        "confidence": "high",
    }
    assert parse_guess("I think it is Will.") is None


def test_context_includes_show_episode_description_and_known_names(
    tmp_path: Path,
) -> None:
    app = _make_voices_app(tmp_path)
    ids = _seed(app)
    with app.app_context():
        contexts = build_episode_contexts([ids["target"]])

    assert [c.episode for c in contexts] == ["Ep. 1"]
    context = contexts[0].text
    assert "Show: Tech Pod" in context
    assert "Episode description: With Will & Brad" in context
    assert "Target speaker label in this episode: SPEAKER_01" in context
    assert "SPEAKER_00 (Brad Shoemaker): Welcome back" in context
    assert "TARGET SPEAKER_01: Thanks Brad" in context


def test_guess_maps_to_existing_identity_spelling(tmp_path: Path) -> None:
    app = _make_voices_app(tmp_path)
    ids = _seed(app)
    prompts: list[str] = []

    def fake(system: str, user: str) -> str:
        prompts.append(user)
        return '{"name": "brad shoemaker", "confidence": "HIGH", "evidence": "x"}'

    with app.app_context():
        guess = guess_speaker_name([ids["target"]], fake)

    assert guess is not None
    assert guess.name == "Brad Shoemaker"
    assert guess.identity_id == ids["brad"]
    assert guess.confidence == "high"
    assert prompts[0].startswith("Known names: Brad Shoemaker")


def test_guess_without_transcript_returns_none(tmp_path: Path) -> None:
    app = _make_voices_app(tmp_path)
    with app.app_context():
        db.create_all()
        assert guess_speaker_name([999], lambda s, u: "{}") is None


def test_guess_route_returns_new_name_and_validates_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _make_voices_app(tmp_path)
    ids = _seed(app)
    monkeypatch.setattr(voices_routes.runtime_config, "llm_api_key", "k", raising=False)
    monkeypatch.setattr(
        voices_routes,
        "complete_chat",
        lambda system, user, config, *, max_tokens: (
            '{"name": "Will Smith", "confidence": "high", '
            '"evidence": "Thanks Brad, good to be here"}'
        ),
    )

    with app.app_context():
        client = app.test_client()
        bad = client.post("/api/voices/guess-name", json={"voiceprint_ids": ["1"]})
        ok = client.post(
            "/api/voices/guess-name", json={"voiceprint_ids": [ids["target"]]}
        )

    assert bad.status_code == 400
    assert ok.status_code == 200
    assert ok.get_json() == {
        "name": "Will Smith",
        "confidence": "high",
        "evidence": "Thanks Brad, good to be here",
        "identity_id": None,
        "agreeing": 1,
        "votes": [
            {
                "episode": "Ep. 1",
                "name": "Will Smith",
                "confidence": "high",
                "evidence": "Thanks Brad, good to be here",
            }
        ],
    }


def test_guess_route_reports_model_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _make_voices_app(tmp_path)
    ids = _seed(app)
    monkeypatch.setattr(voices_routes.runtime_config, "llm_api_key", "k", raising=False)

    def boom(system: str, user: str, config: Any, *, max_tokens: int) -> str:
        raise RuntimeError("down")

    monkeypatch.setattr(voices_routes, "complete_chat", boom)

    with app.app_context():
        res = app.test_client().post(
            "/api/voices/guess-name", json={"voiceprint_ids": [ids["target"]]}
        )

    assert res.status_code == 502


def test_combine_lowers_confidence_when_episodes_disagree() -> None:
    devin = EpisodeVote("A", "Devin", "high", "addressed as Devin")
    devin_b = EpisodeVote("B", "devin", "medium", "thanks Devin")
    noah = EpisodeVote("C", "Noah", "high", "I'm Noah")
    nothing = EpisodeVote("D", None, "low", "")

    winner, agreeing, confidence = _combine([devin, devin_b, noah])
    assert (winner, agreeing, confidence) == (devin, 2, "low")

    assert _combine([devin, devin_b]) == (devin, 2, "medium")
    assert _combine([nothing]) == (None, 0, "low")
    assert _combine([devin, nothing])[2] == "low"
