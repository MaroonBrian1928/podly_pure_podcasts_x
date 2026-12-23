from __future__ import annotations

import json
import sqlite3
import struct
import subprocess
from collections.abc import Generator
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from jinja2 import Template

from app import speaker_roles
from app.extensions import db
from app.models import (
    Feed,
    Identification,
    ModelCall,
    Post,
    SpeakerIdentity,
    SpeakerVoiceprint,
    TranscriptSegment,
)
from app.speaker_roles import (
    AD_VOICES_PROMPT_ENV,
    REGULARS_PROMPT_ENV,
    compute_speaker_roles,
    speaker_roles_for_prompt,
)
from podcast_processor import ad_classifier as ad_classifier_module
from podcast_processor.ad_classifier import AdClassifier
from podcast_processor.prompt import (
    build_speaker_context_for_prompt,
    transcript_excerpt_for_prompt,
)
from podcast_processor.transcribe import Segment
from shared.config import Config
from tests.test_rust_python_parity import _rust_binary_path
from tests.test_speaker_history import make_app

BASE = datetime(2024, 1, 1)
HOST, GUEST, VOICE = "SPEAKER_00", "SPEAKER_01", "SPEAKER_03"
X, Y = (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)
SPACE = "wespeaker-resnet34-lm"

EXPLANATION = (
    'After a speaker label, "regular" marks a voice heard on most of this '
    'show\'s recent episodes, and "ad-voice" marks a voice heard mostly in ads on earlier '
    "episodes. Regulars also read ads, so an ad read by a regular is still an ad. "
    "A voice without a tag may be a guest, a host who wasn't recognised, or a new "
    "ad voice. "
    "The tags are only hints: what is said decides."
)


def near_x(similarity: float) -> tuple[float, float, float]:
    """A unit vector with this cosine similarity to X."""
    return (similarity, 0.0, (1.0 - similarity**2) ** 0.5)


class Show:
    """Seeds episodes; each voice is (content seconds, ad seconds)."""

    def __init__(self) -> None:
        db.create_all()
        db.session.add_all(
            [
                Feed(
                    id=1, title="One", rss_url="https://a/1", voiceprints_enabled=True
                ),
                Feed(
                    id=2, title="Two", rss_url="https://a/2", voiceprints_enabled=True
                ),
            ]
        )
        db.session.flush()
        self.count = 0

    def person(self, name: str) -> int:
        identity = SpeakerIdentity(name=name)
        db.session.add(identity)
        db.session.flush()
        return int(identity.id)

    def episode(
        self,
        day: int | None,
        voices: dict[str, tuple[float, float]] | None = None,
        *,
        feed_id: int = 1,
        ad_label: str = "ad",
    ) -> int:
        self.count += 1
        post = Post(
            feed_id=feed_id,
            guid=f"g{self.count}",
            download_url=f"https://a/{self.count}.mp3",
            title=f"Episode {self.count}",
            release_date=None if day is None else BASE + timedelta(days=day),
        )
        db.session.add(post)
        db.session.flush()
        call = ModelCall(
            post_id=post.id,
            model_name="m",
            prompt="p",
            first_segment_sequence_num=0,
            last_segment_sequence_num=0,
            status="success",
        )
        db.session.add(call)
        db.session.flush()
        clock, sequence = 0.0, 0
        for label, parts in (voices or {}).items():
            for seconds, is_ad in zip(parts, (False, True), strict=True):
                if seconds <= 0:
                    continue
                segment = TranscriptSegment(
                    post_id=post.id,
                    sequence_num=sequence,
                    start_time=clock,
                    end_time=clock + seconds,
                    text="words",
                    speaker_label=label,
                )
                db.session.add(segment)
                db.session.flush()
                if is_ad:
                    db.session.add(
                        Identification(
                            transcript_segment_id=segment.id,
                            model_call_id=call.id,
                            confidence=0.9,
                            label=ad_label,
                        )
                    )
                clock += seconds
                sequence += 1
        db.session.commit()
        return int(post.id)

    def voiceprint(
        self,
        post_id: int,
        label: str,
        *,
        identity: int | None = None,
        status: str = "unknown",
        vector: tuple[float, ...] = Y,
        space: str = SPACE,
        model: str = "m",
    ) -> None:
        db.session.add(
            SpeakerVoiceprint(
                post_id=post_id,
                speaker_label=label,
                model=model,
                space=space,
                dim=len(vector),
                embedding=struct.pack(f"<{len(vector)}f", *vector),
                source="server",
                identity_id=identity,
                match_status=status,
                match_score=0.9,
            )
        )
        db.session.commit()

    def host_history(
        self,
        host: int,
        *,
        episodes: int = 5,
        heard_in: int | None = None,
        host_parts: tuple[float, float] = (300.0, 0.0),
        guest_seconds: float = 300.0,
        status: str = "verified",
    ) -> list[int]:
        ids = []
        for day in range(episodes):
            heard = heard_in is None or day < heard_in
            voices = {GUEST: (guest_seconds, 0.0)}
            if heard:
                voices[HOST] = host_parts
            post_id = self.episode(day, voices)
            self.voiceprint(post_id, GUEST)
            if heard:
                self.voiceprint(post_id, HOST, identity=host, status=status)
            ids.append(post_id)
        return ids

    def current(
        self, host: int | None = None, *, status: str = "auto", day: int | None = 100
    ) -> int:
        post_id = self.episode(day, {HOST: (300.0, 0.0)})
        self.voiceprint(post_id, HOST, identity=host, status=status)
        return post_id

    def announcer(
        self,
        day: int,
        parts: tuple[float, float] = (0.0, 30.0),
        *,
        vector: tuple[float, ...] = X,
        **kwargs: Any,
    ) -> int:
        """An episode with an unnamed voice."""
        feed_id = kwargs.pop("feed_id", 1)
        ad_label = kwargs.pop("ad_label", "ad")
        post_id = self.episode(day, {VOICE: parts}, feed_id=feed_id, ad_label=ad_label)
        self.voiceprint(post_id, VOICE, vector=vector, **kwargs)
        return post_id


@pytest.fixture
def show(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[Show]:
    monkeypatch.setenv("PODLY_RUST_SPEAKERS_ENABLED", "false")
    monkeypatch.setenv(REGULARS_PROMPT_ENV, "true")
    monkeypatch.setenv(AD_VOICES_PROMPT_ENV, "true")
    with make_app(tmp_path).app_context():
        yield Show()


@pytest.fixture
def roles(tmp_path: Path, show: Show) -> Any:
    """Roles from Python, checked against the real Rust binary when built."""

    def compute(post_id: int) -> dict[str, str]:
        result = compute_speaker_roles(post_id)
        binary = _rust_binary_path()
        if binary is not None:
            assert _rust_roles(binary, tmp_path / "speakers.db", post_id) == result
        return result

    return compute


def _rust_roles(binary: Path, db_path: Path, post_id: int) -> dict[str, str]:
    request = {"post_id": post_id, **asdict(speaker_roles.LIMITS)}
    proc = subprocess.run(
        [
            str(binary),
            "speakers",
            "roles",
            "--db",
            str(db_path),
            "--request-json",
            json.dumps(request),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)["result"]


# --- regular ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("history", "expected"),
    [
        ({}, True),
        ({"episodes": 4}, False),
        ({"heard_in": 3}, True),
        ({"heard_in": 2}, False),
        ({"host_parts": (60.0, 0.0), "guest_seconds": 60.0}, True),
        ({"host_parts": (59.9, 0.0), "guest_seconds": 60.0}, False),
        ({"host_parts": (75.0, 0.0), "guest_seconds": 1425.0}, True),
        ({"host_parts": (74.0, 0.0), "guest_seconds": 1425.0}, False),
        ({"host_parts": (11.0, 89.0)}, True),
        ({"status": "auto"}, True),
        ({"status": "review"}, False),
    ],
)
def test_regular_thresholds(
    show: Show, roles: Any, history: dict[str, Any], expected: bool
) -> None:
    host = show.person("Alice")
    show.host_history(host, **history)
    assert roles(show.current(host)) == ({HOST: "regular"} if expected else {})


def test_regular_median_covers_only_episodes_with_the_voice(
    show: Show, roles: Any
) -> None:
    host = show.person("Alice")
    show.host_history(
        host, episodes=5, heard_in=3, host_parts=(100.0, 0.0), guest_seconds=500.0
    )
    assert roles(show.current(host)) == {HOST: "regular"}


def test_pooled_ad_share_turns_a_regular_into_an_ad_voice(
    show: Show, roles: Any
) -> None:
    host = show.person("Announcer")
    show.host_history(host, host_parts=(10.0, 90.0), guest_seconds=100.0)
    assert roles(show.current(host)) == {HOST: "ad-voice"}


@pytest.mark.parametrize("status", ["review", "unknown", "held"])
def test_unconfirmed_identity_in_the_episode_gets_no_role(
    show: Show, roles: Any, status: str
) -> None:
    host = show.person("Alice")
    show.host_history(host)
    assert roles(show.current(host, status=status)) == {}


def test_host_reading_ads_stays_regular_despite_matching_ad_voices(
    show: Show, roles: Any
) -> None:
    host = show.person("Alice")
    show.host_history(host, host_parts=(200.0, 100.0))
    for day in (50, 51):
        post_id = show.episode(day, {VOICE: (0.0, 30.0)})
        show.voiceprint(post_id, VOICE, vector=X)
    current = show.episode(100, {HOST: (300.0, 0.0)})
    show.voiceprint(current, HOST, identity=host, status="auto", vector=X)
    assert roles(current) == {HOST: "regular"}


# --- history window --------------------------------------------------------


def test_no_release_date_means_no_roles(show: Show, roles: Any) -> None:
    host = show.person("Alice")
    show.host_history(host)
    assert roles(show.current(host, day=None)) == {}
    assert roles(show.current(host)) == {HOST: "regular"}


def test_history_leaves_out_later_and_undated_episodes(show: Show, roles: Any) -> None:
    host = show.person("Alice")
    history = show.host_history(host)
    current = show.current(host, day=2)
    assert roles(current) == {}
    db.session.get(Post, history[0]).release_date = None
    db.session.commit()
    assert roles(show.current(host)) == {HOST: "regular"}
    db.session.get(Post, current).release_date = None
    db.session.commit()
    assert roles(show.current(host, day=50)) == {}


def test_same_release_date_is_ordered_by_id(show: Show, roles: Any) -> None:
    first, second, third = (show.announcer(1) for _ in range(3))
    assert roles(first) == {}
    assert roles(second) == {}
    assert roles(third) == {VOICE: "ad-voice"}


def test_history_leaves_out_other_feeds(show: Show, roles: Any) -> None:
    show.announcer(1)
    show.announcer(2, feed_id=2)
    current = show.announcer(100, (30.0, 0.0))
    assert roles(current) == {}
    show.announcer(3)
    assert roles(current) == {VOICE: "ad-voice"}


def test_current_episode_ad_labels_are_not_used(show: Show, roles: Any) -> None:
    show.announcer(1)
    assert roles(show.announcer(100, (0.0, 30.0))) == {}


def test_history_is_the_latest_twenty_with_voiceprints(show: Show, roles: Any) -> None:
    show.announcer(1)
    show.announcer(2)
    for day in range(3, 21):
        post_id = show.episode(day, {GUEST: (60.0, 0.0)})
        show.voiceprint(post_id, GUEST)
    show.episode(21, {GUEST: (60.0, 0.0)})
    current = show.announcer(100, (30.0, 0.0))
    assert roles(current) == {VOICE: "ad-voice"}
    post_id = show.episode(22, {GUEST: (60.0, 0.0)})
    show.voiceprint(post_id, GUEST)
    assert roles(current) == {}


# --- ad voice --------------------------------------------------------------


@pytest.mark.parametrize(
    ("episodes", "parts", "expected"),
    [
        (2, (10.0, 90.0), True),
        (2, (11.0, 89.0), False),
        (1, (0.0, 100.0), False),
    ],
)
def test_ad_voice_from_a_recognised_identity(
    show: Show,
    roles: Any,
    episodes: int,
    parts: tuple[float, float],
    expected: bool,
) -> None:
    announcer = show.person("Announcer")
    for day in range(episodes):
        show.announcer(day, parts, identity=announcer, status="verified", vector=Y)
    current = show.announcer(100, identity=announcer, status="auto", vector=X)
    assert roles(current) == ({VOICE: "ad-voice"} if expected else {})


@pytest.mark.parametrize(
    ("second", "expected"),
    [
        ({}, True),
        ({"vector": near_x(0.801)}, True),
        ({"vector": near_x(0.799)}, False),
        ({"space": "other"}, False),
        ({"vector": (1.0, 0.0)}, False),
        ({"parts": (1.0, 9.0)}, True),
        ({"parts": (0.0, 9.9)}, False),
        ({"parts": (11.0, 89.0)}, False),
        ({"ad_label": "kept_promo"}, False),
        ({"ad_label": "ad_candidate"}, False),
    ],
)
def test_ad_voice_from_two_earlier_voiceprints(
    show: Show, roles: Any, second: dict[str, Any], expected: bool
) -> None:
    show.announcer(1)
    show.announcer(2, **second)
    current = show.announcer(100, (30.0, 0.0))
    assert roles(current) == ({VOICE: "ad-voice"} if expected else {})


def test_two_labels_of_one_episode_are_one_match(show: Show, roles: Any) -> None:
    post_id = show.episode(1, {VOICE: (0.0, 30.0), GUEST: (0.0, 30.0)})
    show.voiceprint(post_id, VOICE, vector=X)
    show.voiceprint(post_id, GUEST, vector=X)
    other = show.episode(2, {GUEST: (0.0, 30.0)})
    show.voiceprint(other, GUEST, vector=Y)
    assert roles(show.announcer(100, (30.0, 0.0))) == {}


@pytest.mark.parametrize(
    ("parts", "vector", "expected"),
    [
        ((51.0, 49.0), X, False),
        ((50.0, 50.0), X, True),
        ((51.0, 49.0), near_x(0.799), True),
    ],
)
def test_similar_content_voice_blocks_the_ad_voice_role(
    show: Show,
    roles: Any,
    parts: tuple[float, float],
    vector: tuple[float, ...],
    expected: bool,
) -> None:
    show.announcer(1)
    show.announcer(2)
    show.announcer(3, parts, vector=vector)
    current = show.announcer(100, (30.0, 0.0))
    assert roles(current) == ({VOICE: "ad-voice"} if expected else {})


def test_overlapping_and_integer_times_are_read_the_same(
    show: Show, roles: Any, tmp_path: Path
) -> None:
    host = show.person("Alice")
    history = show.host_history(host, host_parts=(59.0, 0.0), guest_seconds=59.0)
    current = show.current(host)
    assert roles(current) == {}
    with sqlite3.connect(tmp_path / "speakers.db") as con:
        for post_id in history:
            con.execute(
                "INSERT INTO transcript_segment "
                "(post_id, sequence_num, start_time, end_time, text, speaker_label) "
                "VALUES (?, 50, 100, 118, 'x', ?)",
                (post_id, HOST),
            )
    con.close()
    # Host speech was 59-118; the added segment overlaps all of its end.
    assert roles(current) == {}
    with sqlite3.connect(tmp_path / "speakers.db") as con:
        con.execute(
            "UPDATE transcript_segment SET end_time = 119 WHERE sequence_num = 50"
        )
    con.close()
    db.session.expire_all()
    assert roles(current) == {HOST: "regular"}


# --- flags, fallback and errors --------------------------------------------


def seed_both_roles(show: Show) -> tuple[int, int]:
    """A regular host and an unnamed announcer; returns (post id, host id)."""
    host = show.person("Alice")
    show.host_history(host)
    show.announcer(50)
    show.announcer(51)
    current = show.episode(100, {HOST: (300.0, 0.0), VOICE: (30.0, 0.0)})
    show.voiceprint(current, HOST, identity=host, status="auto")
    show.voiceprint(current, VOICE, vector=X)
    return current, host


@pytest.mark.parametrize(
    ("regulars", "ad_voices", "expected"),
    [
        ("true", "true", {HOST: "regular", VOICE: "ad-voice"}),
        ("true", "false", {HOST: "regular"}),
        ("false", "true", {VOICE: "ad-voice"}),
        ("false", "false", {}),
        (None, None, {}),
    ],
)
def test_each_flag_controls_its_own_role(
    show: Show,
    monkeypatch: pytest.MonkeyPatch,
    regulars: str | None,
    ad_voices: str | None,
    expected: dict[str, str],
) -> None:
    current, _ = seed_both_roles(show)
    for name, value in (
        (REGULARS_PROMPT_ENV, regulars),
        (AD_VOICES_PROMPT_ENV, ad_voices),
    ):
        if value is None:
            monkeypatch.delenv(name)
        else:
            monkeypatch.setenv(name, value)
    assert speaker_roles_for_prompt(current) == expected


def test_shows_without_voiceprints_get_no_roles(show: Show) -> None:
    current, _ = seed_both_roles(show)
    db.session.get(Feed, 1).voiceprints_enabled = False
    db.session.commit()
    assert speaker_roles_for_prompt(current) == {}


def test_rust_path_is_used(
    show: Show, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary = _rust_binary_path()
    if binary is None:
        pytest.skip("podly_tools binary not built")
    current, _ = seed_both_roles(show)
    monkeypatch.setenv("PODLY_RUST_TOOLS_BIN", str(binary))
    monkeypatch.setenv("PODLY_RUST_SPEAKERS_ENABLED", "true")
    monkeypatch.setattr(
        speaker_roles, "_sidecar_db_path", lambda: tmp_path / "speakers.db"
    )

    def no_fallback(_post_id: int) -> dict[str, str]:
        raise AssertionError("fell back to Python")

    monkeypatch.setattr(speaker_roles, "compute_speaker_roles", no_fallback)
    assert speaker_roles_for_prompt(current) == {HOST: "regular", VOICE: "ad-voice"}


@pytest.mark.parametrize("payload", [None, [], {HOST: "host"}])
def test_bad_rust_result_falls_back_to_python(
    show: Show, monkeypatch: pytest.MonkeyPatch, payload: Any
) -> None:
    current, _ = seed_both_roles(show)
    monkeypatch.setattr(speaker_roles, "try_speakers", lambda *_a, **_k: payload)
    assert speaker_roles_for_prompt(current) == {HOST: "regular", VOICE: "ad-voice"}


# --- prompts ---------------------------------------------------------------

TEMPLATE = Template("{{ speaker_context }}\n{{ transcript }}")

PLAIN_PROMPT = (
    "Speaker context: the dominant labeled speakers are SPEAKER_00 (91%) and "
    "SPEAKER_03 (9%) across this transcript.\n"
    "[TRANSCRIPT START]\n"
    "[0.0][speaker=SPEAKER_00] words\n"
    "[300.0][speaker=SPEAKER_03] words\n"
    "[TRANSCRIPT END]"
)
ROLE_PROMPT = (
    "Speaker context: the dominant labeled speakers are SPEAKER_00 (91%) and "
    f"SPEAKER_03 (9%) across this transcript. {EXPLANATION}\n"
    "[TRANSCRIPT START]\n"
    "[0.0][speaker=SPEAKER_00 regular] words\n"
    "[300.0][speaker=SPEAKER_03 ad-voice] words\n"
    "[TRANSCRIPT END]"
)


def _prompt(classifier: AdClassifier, post_id: int) -> str:
    post = db.session.get_one(Post, post_id)
    segments = post.segments.all()
    return classifier._generate_user_prompt(
        current_chunk_db_segments=segments,
        all_transcript_segments=segments,
        post=post,
        user_prompt_template=TEMPLATE,
        includes_start=True,
        includes_end=True,
    )


@pytest.fixture
def classifier(show: Show, test_config: Config) -> AdClassifier:
    return AdClassifier(config=test_config, db_session=db.session)


def test_prompt_carries_roles_and_survives_a_rename(
    show: Show, classifier: AdClassifier, test_config: Config
) -> None:
    current, host = seed_both_roles(show)
    assert _prompt(classifier, current) == ROLE_PROMPT
    db.session.get(SpeakerIdentity, host).name = "Somebody Else"
    db.session.commit()
    renamed = AdClassifier(config=test_config, db_session=db.session)
    assert _prompt(renamed, current) == ROLE_PROMPT


def test_prompt_is_unchanged_with_the_flags_off(
    show: Show, classifier: AdClassifier, monkeypatch: pytest.MonkeyPatch
) -> None:
    current, _ = seed_both_roles(show)
    monkeypatch.setenv(REGULARS_PROMPT_ENV, "false")
    monkeypatch.setenv(AD_VOICES_PROMPT_ENV, "false")
    assert _prompt(classifier, current) == PLAIN_PROMPT


def test_prompt_is_unchanged_without_roles(
    show: Show, classifier: AdClassifier
) -> None:
    current = show.episode(100, {HOST: (300.0, 0.0), VOICE: (30.0, 0.0)})
    assert _prompt(classifier, current) == PLAIN_PROMPT


def test_an_error_is_logged_and_gives_the_plain_prompt(
    show: Show,
    classifier: AdClassifier,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current, _ = seed_both_roles(show)
    logged = []

    def fail(_post_id: int) -> dict[str, str]:
        raise RuntimeError("boom")

    monkeypatch.setattr(speaker_roles, "compute_speaker_roles", fail)
    monkeypatch.setattr(
        speaker_roles.LOGGER, "exception", lambda *args: logged.append(args)
    )
    assert _prompt(classifier, current) == PLAIN_PROMPT
    assert logged == [("Failed to work out speaker roles for post %s", current)]


def test_roles_are_worked_out_once_per_run(
    show: Show, classifier: AdClassifier, monkeypatch: pytest.MonkeyPatch
) -> None:
    current, _ = seed_both_roles(show)
    calls: list[int] = []
    prompts: list[str] = []

    def count(post_id: int) -> dict[str, str]:
        calls.append(post_id)
        return {HOST: "regular", VOICE: "ad-voice"}

    def process_chunk(*, user_prompt_str: str, **_kwargs: Any) -> list[Any]:
        prompts.append(user_prompt_str)
        return []

    monkeypatch.setattr(ad_classifier_module, "speaker_roles_for_prompt", count)
    monkeypatch.setattr(classifier, "_process_chunk", process_chunk)
    classifier.config.processing.num_segments_to_input_to_prompt = 1
    post = db.session.get_one(Post, current)

    def classify() -> None:
        classifier.classify(
            transcript_segments=post.segments.all(),
            system_prompt="system",
            user_prompt_template=TEMPLATE,
            post=post,
        )

    classify()
    assert len(prompts) == 2
    assert all(EXPLANATION in prompt for prompt in prompts)
    assert "[speaker=SPEAKER_03 ad-voice]" in prompts[1]
    assert calls == [current]
    classify()
    assert calls == [current, current]


def test_roles_of_absent_labels_add_no_explanation() -> None:
    segments = [Segment(start=0.0, end=10.0, text="hi", speaker_label=HOST)]
    assert build_speaker_context_for_prompt(segments, {VOICE: "ad-voice"}) == (
        "Speaker context: the dominant labeled speaker is SPEAKER_00 (100%) "
        "across this transcript."
    )


def test_only_lines_of_voices_with_a_role_change() -> None:
    segments = [
        Segment(start=0.0, end=1.0, text="hi", speaker_label=HOST),
        Segment(start=1.0, end=2.0, text="hello", speaker_label=GUEST),
        Segment(start=2.0, end=3.0, text="bye"),
    ]
    assert transcript_excerpt_for_prompt(
        segments, False, False, speaker_roles={HOST: "regular"}
    ) == (
        "[0.0][speaker=SPEAKER_00 regular] hi\n"
        "[1.0][speaker=SPEAKER_01] hello\n"
        "[2.0] bye"
    )


# --- eval script -----------------------------------------------------------


def _store_prompt(post_id: int, prompt: str, first: int, last: int) -> None:
    db.session.add(
        ModelCall(
            post_id=post_id,
            model_name="eval-model",
            prompt=prompt,
            first_segment_sequence_num=first,
            last_segment_sequence_num=last,
            status="success",
        )
    )
    db.session.commit()


def _dry_run(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    db_path: Path,
    post_id: int,
    *extra: str,
) -> str:
    import asyncio

    from scripts import eval_ad_prompt

    async def no_model(*_args: Any) -> Any:
        raise AssertionError("called a model")

    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.setattr(eval_ad_prompt, "call_model", no_model)
    monkeypatch.setattr(
        "sys.argv",
        [
            "eval_ad_prompt.py",
            "--db",
            str(db_path),
            "--variant",
            "current",
            "--model",
            "eval-model",
            "--posts",
            str(post_id),
            "--dry-run",
            *extra,
        ],
    )
    asyncio.run(eval_ad_prompt.main())
    return capsys.readouterr().out


CONTEXT_LINE = (
    "Speaker context: the dominant labeled speakers are SPEAKER_00 (91%) and "
    "SPEAKER_03 (9%) across this transcript."
)


@pytest.mark.parametrize(
    ("choice", "host_tag", "voice_tag"),
    [
        (None, "SPEAKER_00", "SPEAKER_03"),
        ("none", "SPEAKER_00", "SPEAKER_03"),
        ("regulars", "SPEAKER_00 regular", "SPEAKER_03"),
        ("ad-voices", "SPEAKER_00", "SPEAKER_03 ad-voice"),
        ("both", "SPEAKER_00 regular", "SPEAKER_03 ad-voice"),
    ],
)
def test_eval_dry_run_prints_the_prompts(
    show: Show,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    choice: str | None,
    host_tag: str,
    voice_tag: str,
) -> None:
    current, _ = seed_both_roles(show)
    _store_prompt(
        current,
        'You are analyzing "One"\n\n[TRANSCRIPT START]\n'
        "[0.0][speaker=SPEAKER_00] he said [speaker=SPEAKER_00]",
        0,
        0,
    )
    _store_prompt(
        current,
        'Podcast: "One"\n\n[300.0][speaker=SPEAKER_03 regular] words\n[TRANSCRIPT END]',
        1,
        1,
    )
    extra = () if choice is None else ("--speaker-roles", choice)
    out = _dry_run(monkeypatch, capsys, tmp_path / "speakers.db", current, *extra)

    context = (
        CONTEXT_LINE if choice in (None, "none") else f"{CONTEXT_LINE} {EXPLANATION}"
    )
    head = f'Podcast: "One"\nEpisode: "Episode 8"\n\n{context}\n\n'
    assert out.split(" system ===\n")[1].split(f"=== post {current} chunk 1 ===\n")[
        1
    ] == (
        f"{head}[TRANSCRIPT START]\n"
        f"[0.0][speaker={host_tag}] he said [speaker=SPEAKER_00]\n"
        f"=== post {current} chunk 2 ===\n"
        f"{head}[300.0][speaker={voice_tag}] words\n[TRANSCRIPT END]\n"
    )


def test_eval_gives_no_roles_when_voiceprints_are_off(
    show: Show, tmp_path: Path
) -> None:
    from scripts.eval_ad_prompt import load_speaker_roles

    current, _ = seed_both_roles(show)
    path = tmp_path / "speakers.db"
    assert load_speaker_roles(path, current, "regulars") == {HOST: "regular"}
    db.session.get(Feed, 1).voiceprints_enabled = False
    db.session.commit()
    assert load_speaker_roles(path, current, "both") == {}


@pytest.mark.parametrize(
    "arguments",
    [
        ("--variant", "legacy", "--dry-run", "--speaker-roles", "both"),
        (
            "--variant",
            "current",
            "--dry-run",
            "--strip-audio-cues",
            "--speaker-roles",
            "both",
        ),
        ("--variant", "current"),
    ],
)
def test_eval_rejects_incompatible_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arguments: tuple[str, ...]
) -> None:
    import asyncio

    from scripts import eval_ad_prompt

    monkeypatch.setattr(
        "sys.argv",
        [
            "eval_ad_prompt.py",
            "--db",
            str(tmp_path / "x.db"),
            "--posts",
            "1",
            *arguments,
        ],
    )
    with pytest.raises(SystemExit) as error:
        asyncio.run(eval_ad_prompt.main())
    assert error.value.code == 2
