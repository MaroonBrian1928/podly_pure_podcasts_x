from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

from jinja2 import Template
from litellm.types.utils import Choices, Message

from app.config_store import (
    _apply_top_level_env_overrides,
    ensure_defaults,
    read_combined,
    to_pydantic_config,
    update_combined,
)
from app.extensions import db
from app.models import (
    AudioSegment,
    Feed,
    Identification,
    ModelCall,
    Post,
    TranscriptSegment,
)
from app.routes.config_routes import (
    _build_env_override_metadata,
    _sanitize_config_for_client,
    _strip_env_overridden_fields,
)
from podcast_processor.ad_classifier import (
    AdClassifier,
    ClassificationOutputTruncatedError,
)
from podcast_processor.llm_model_call_utils import LLMRequestTooLargeError
from podcast_processor.prompt import (
    DEFAULT_SYSTEM_PROMPT_PATH,
    DEFAULT_USER_PROMPT_TEMPLATE_PATH,
)
from podcast_processor.spans_output import (
    OneShotAdSegment,
    OneShotResponse,
    deduplicate_spans,
    parse_spans_response,
)
from podcast_processor.stream_builder import (
    build_merged_stream,
    build_transcript_csv,
    load_spans_prompts,
    render_spans_user_prompt,
)
from shared.config import GroqWhisperConfig
from shared.test_utils import create_standard_test_config

GOLDEN_DIR = Path(__file__).resolve().parent / "fixtures" / "spans_prompts"


def _make_segment(
    segment_id: int,
    sequence_num: int,
    start: float,
    end: float,
    text: str = "seg",
    speaker_label: str | None = None,
) -> TranscriptSegment:
    return TranscriptSegment(
        id=segment_id,
        post_id=1,
        sequence_num=sequence_num,
        start_time=start,
        end_time=end,
        text=text,
        speaker_label=speaker_label,
    )


def _make_live_test_config() -> Any:
    config = create_standard_test_config()
    config.whisper = GroqWhisperConfig(api_key="test")
    return config


def _make_unit_classifier(config: Any | None = None) -> AdClassifier:
    return AdClassifier(
        config=config or create_standard_test_config(),
        model_call_query=MagicMock(),
        identification_query=MagicMock(),
        db_session=MagicMock(),
    )


def _make_litellm_response(
    content: str, *, finish_reason: str = "stop"
) -> SimpleNamespace:
    choice = Choices(
        finish_reason=finish_reason,
        index=0,
        message=Message(content=content, role="assistant"),
    )
    usage = SimpleNamespace(
        prompt_tokens=100,
        completion_tokens=20,
        total_tokens=120,
        prompt_tokens_details=None,
    )
    return SimpleNamespace(choices=[choice], usage=usage, service_tier=None)


# ---------------------------------------------------------------------------
# 1. Golden prompt tests against b84a306 live fixtures
# ---------------------------------------------------------------------------


def test_golden_spans_csv_prompts_match_live_b84a306() -> None:
    inputs = json.loads((GOLDEN_DIR / "inputs.json").read_text(encoding="utf-8"))
    post = SimpleNamespace(**inputs["post"])
    segments = [SimpleNamespace(**s) for s in inputs["csv_segments"]]
    total_duration = float(segments[-1].end_time)

    system_prompt, _ = load_spans_prompts(enriched=False)
    user_single = render_spans_user_prompt(
        chunk=segments,
        post=post,
        total_duration=total_duration,
        chunk_index=0,
        total_chunks=1,
        enriched=False,
    )
    user_multi_chunk2 = render_spans_user_prompt(
        chunk=segments[2:],
        post=post,
        total_duration=total_duration,
        chunk_index=1,
        total_chunks=2,
        enriched=False,
    )

    assert system_prompt == (GOLDEN_DIR / "csv_system_prompt.txt").read_text(
        encoding="utf-8"
    )
    assert user_single == (GOLDEN_DIR / "csv_user_prompt_single.txt").read_text(
        encoding="utf-8"
    )
    assert user_multi_chunk2 == (
        GOLDEN_DIR / "csv_user_prompt_multi_chunk2.txt"
    ).read_text(encoding="utf-8")


def test_golden_spans_enriched_prompts_match_live_b84a306() -> None:
    inputs = json.loads((GOLDEN_DIR / "inputs.json").read_text(encoding="utf-8"))
    post = SimpleNamespace(**inputs["post"])
    # Main stores speaker labels on `speaker_label` (live used `speaker`).
    segments = [
        SimpleNamespace(
            sequence_num=s["sequence_num"],
            start_time=s["start_time"],
            end_time=s["end_time"],
            text=s["text"],
            speaker_label=s["speaker"],
        )
        for s in inputs["enriched_segments"]
    ]
    audio_segments = [SimpleNamespace(**a) for a in inputs["audio_segments"]]
    total_duration = float(segments[-1].end_time)

    system_prompt, _ = load_spans_prompts(enriched=True)
    user_prompt = render_spans_user_prompt(
        chunk=segments,
        post=post,
        total_duration=total_duration,
        chunk_index=0,
        total_chunks=1,
        enriched=True,
        audio_segments=audio_segments,
    )

    assert system_prompt == (GOLDEN_DIR / "enriched_system_prompt.txt").read_text(
        encoding="utf-8"
    )
    assert user_prompt == (GOLDEN_DIR / "enriched_user_prompt.txt").read_text(
        encoding="utf-8"
    )


def test_build_transcript_csv_and_merged_stream_formatting() -> None:
    segments = [
        _make_segment(1, 0, 10.04, 12.31, "alpha", speaker_label="SPEAKER_00"),
        _make_segment(2, 1, 12.86, 15.00345, "beta, gamma", speaker_label=None),
    ]
    csv_text = build_transcript_csv(segments)
    assert csv_text == (
        '"start_time","end_time","text"\n'
        '10.04,12.31,"alpha"\n'
        '12.86,15.0035,"beta, gamma"'
    )

    audio = [
        SimpleNamespace(label="music", start_time=12.3, end_time=12.85),
        SimpleNamespace(label="noEnergy", start_time=15.1, end_time=17.5),
        SimpleNamespace(label="speech", start_time=17.5, end_time=25.0),
    ]
    stream = build_merged_stream(segments, audio)
    assert stream == (
        "[10.0-12.3] SPEAKER_00: alpha\n"
        "[12.3-12.8] [MUSIC] (0.5s)\n"
        "[12.9-15.0] ?: beta, gamma\n"
        "[15.1-17.5] [SILENCE] (2.4s)"
    )


# ---------------------------------------------------------------------------
# 2. Duration-based chunking tests (boundaries, overlap, end-coverage, guard)
# ---------------------------------------------------------------------------


def test_duration_chunking_single_chunk_when_within_max() -> None:
    classifier = _make_unit_classifier()
    segments = [
        _make_segment(i + 1, i, float(i * 60), float((i + 1) * 60)) for i in range(60)
    ]  # 3600s total

    chunks = classifier._build_duration_chunks(segments, max_duration=7200, overlap=900)
    assert len(chunks) == 1
    assert chunks[0] == segments


def test_duration_chunking_matches_live_maybe_chunk_transcript_exactly() -> None:
    classifier = _make_unit_classifier()
    # 13000s episode (~3.6h) with max=7200, overlap=900 (step=6300):
    # Live's _maybe_chunk_transcript loops while chunk_start < last_end with no early
    # stop, producing:
    # - Chunk 1: [0, 7200) -> 0..7100
    # - Chunk 2: [6300, 13500) -> 6300..12900
    # - Chunk 3: [12600, 19800) -> 12600..12900 (overlap tail)
    segments = [
        _make_segment(i + 1, i, float(i * 100), float((i + 1) * 100))
        for i in range(130)
    ]

    chunks = classifier._build_duration_chunks(segments, max_duration=7200, overlap=900)
    assert len(chunks) == 3
    assert (chunks[0][0].start_time, chunks[0][-1].start_time) == (0.0, 7100.0)
    assert (chunks[1][0].start_time, chunks[1][-1].start_time) == (6300.0, 12900.0)
    assert (chunks[2][0].start_time, chunks[2][-1].start_time) == (12600.0, 12900.0)
    # Overlap region [6300, 7200) is present in both chunk 0 and chunk 1.
    c0_ids = {s.id for s in chunks[0]}
    c1_ids = {s.id for s in chunks[1]}
    overlap_starts = sorted(s.start_time for s in segments if s.id in (c0_ids & c1_ids))
    assert overlap_starts == [6300.0 + 100.0 * k for k in range(9)]

    # 10000s episode: chunk starts at 0, 6300, then 12600 >= 10000 -> 2 chunks.
    shorter = segments[:100]
    shorter_chunks = classifier._build_duration_chunks(
        shorter, max_duration=7200, overlap=900
    )
    assert len(shorter_chunks) == 2
    assert (shorter_chunks[0][0].start_time, shorter_chunks[0][-1].start_time) == (
        0.0,
        7100.0,
    )
    assert (shorter_chunks[1][0].start_time, shorter_chunks[1][-1].start_time) == (
        6300.0,
        9900.0,
    )


def test_duration_chunking_overlap_guard_prevents_infinite_loop() -> None:
    classifier = _make_unit_classifier()
    segments = [
        _make_segment(i + 1, i, float(i * 5), float((i + 1) * 5)) for i in range(4)
    ]  # 20s total

    chunks = classifier._build_duration_chunks(segments, max_duration=10, overlap=15)
    assert len(chunks) >= 2
    assert chunks[0][0].start_time == 0.0
    assert chunks[-1][-1].end_time == 20.0


# ---------------------------------------------------------------------------
# 3. Span parsing, midpoint mapping (bde43d3), and cross-chunk merge
# ---------------------------------------------------------------------------


def test_parse_spans_response_json_fallback_skips_invalid_segments() -> None:
    response = (
        '{"ad_segments": ['
        '{"start_time": 10.0, "end_time": 20.0, "confidence": 0.91, "reason": "ad"},'
        '{"start_time": 21.0, "end_time": 25.0, "confidence": 1.5, "reason": "bad"}'
        "]}"
    )
    parsed = parse_spans_response(response)
    assert len(parsed) == 1
    assert parsed[0].start_time == 10.0
    assert parsed[0].end_time == 20.0
    assert parsed[0].confidence == 0.91


def test_deduplicate_spans_merges_overlap_and_keeps_higher_confidence() -> None:
    merged = deduplicate_spans(
        [
            OneShotAdSegment(
                start_time=10.0,
                end_time=20.0,
                confidence=0.6,
                ad_type="house_ad",
                reason="first",
            ),
            OneShotAdSegment(
                start_time=18.0,
                end_time=25.0,
                confidence=0.9,
                ad_type="sponsor",
                reason="second",
            ),
            OneShotAdSegment(start_time=30.0, end_time=35.0, confidence=0.7),
        ]
    )
    assert len(merged) == 2
    assert merged[0].start_time == 10.0
    assert merged[0].end_time == 25.0
    assert merged[0].confidence == 0.9
    assert merged[1].start_time == 30.0
    assert merged[1].end_time == 35.0


def test_create_spans_identifications_midpoint_rule_and_candidate_labeling() -> None:
    config = create_standard_test_config()
    config.output.min_confidence = 0.7
    classifier = _make_unit_classifier(config)
    model_call = ModelCall(
        id=42,
        post_id=1,
        model_name="openai/gpt-5-mini",
        prompt="prompt",
        first_segment_sequence_num=0,
        last_segment_sequence_num=4,
        status="success",
    )
    # Segment 2 starts at 38.566 while ad ends at 38.6 -> midpoint is 39.283 (>= 38.6),
    # so bde43d3 midpoint check must NOT pull segment 2 into the ad!
    transcript_segments = [
        _make_segment(
            1, 0, 30.0, 38.566
        ),  # mid=34.283 -> inside both spans -> 0.95 (ad)
        _make_segment(2, 1, 38.566, 40.0),  # mid=39.283 -> outside 38.6 -> NOT marked
        _make_segment(
            3, 2, 50.0, 52.0
        ),  # mid=51.0 -> inside [50, 52) -> 0.6 (ad_candidate)
        _make_segment(
            4, 3, 52.0, 54.0
        ),  # mid=53.0 -> equal to span.start? [53, 55) -> included!
        _make_segment(
            5, 4, 54.0, 56.0
        ),  # mid=55.0 == span.end -> excluded (< span.end)
    ]
    ad_spans = [
        OneShotAdSegment(start_time=29.0, end_time=38.6, confidence=0.8),
        OneShotAdSegment(start_time=31.0, end_time=38.6, confidence=0.95),
        OneShotAdSegment(start_time=50.0, end_time=52.0, confidence=0.6),
        OneShotAdSegment(start_time=53.0, end_time=55.0, confidence=0.65),
    ]

    with patch.object(
        classifier, "_insert_identifications_batched", return_value=3
    ) as mock_insert:
        inserted = classifier._create_spans_identifications(
            ad_spans=ad_spans,
            transcript_segments=transcript_segments,
            model_call=model_call,
        )

    assert inserted == 3
    rows = mock_insert.call_args.args[0]
    assert rows == [
        {
            "transcript_segment_id": 1,
            "model_call_id": 42,
            "label": "ad",
            "confidence": 0.95,
        },
        {
            "transcript_segment_id": 3,
            "model_call_id": 42,
            "label": "ad_candidate",
            "confidence": 0.6,
        },
        {
            "transcript_segment_id": 4,
            "model_call_id": 42,
            "label": "ad_candidate",
            "confidence": 0.65,
        },
    ]


# ---------------------------------------------------------------------------
# 4. End-to-end AdClassifier tests: defaults byte-identical, spans mode,
#    structured outputs, model override, and token-limit shrinking
# ---------------------------------------------------------------------------


def _seed_post(
    *,
    title: str,
    description: str,
    segments_data: list[dict[str, Any]],
    audio_data: list[dict[str, Any]] | None = None,
) -> tuple[Post, list[TranscriptSegment]]:
    feed = Feed(title="Test Feed", rss_url=f"https://example.com/{title}.xml")
    db.session.add(feed)
    db.session.flush()

    post = Post(
        feed_id=feed.id,
        guid=f"guid-{title}",
        download_url=f"https://example.com/{title}.mp3",
        title=title,
        description=description,
        whitelisted=True,
    )
    db.session.add(post)
    db.session.flush()

    segs: list[TranscriptSegment] = []
    for item in segments_data:
        seg = TranscriptSegment(
            post_id=post.id,
            sequence_num=item["sequence_num"],
            start_time=item["start_time"],
            end_time=item["end_time"],
            text=item["text"],
            speaker_label=item.get("speaker_label", item.get("speaker")),
        )
        db.session.add(seg)
        segs.append(seg)

    for a in audio_data or []:
        db.session.add(
            AudioSegment(
                post_id=post.id,
                label=a["label"],
                start_time=a["start_time"],
                end_time=a["end_time"],
            )
        )

    db.session.commit()
    return post, segs


def test_default_config_is_byte_identical_in_prompts_and_chunks(app: Any) -> None:
    with app.app_context():
        config = _make_live_test_config()
        config.enable_boundary_refinement = False
        config.processing.num_segments_to_input_to_prompt = 3
        config.processing.max_overlap_segments = 1

        # Verify default field values
        assert config.classifier_max_chunk_seconds is None
        assert config.classifier_chunk_overlap_seconds == 0
        assert config.classifier_output_format == "offsets"
        assert config.classifier_model is None

        segments_data = [
            {
                "sequence_num": i,
                "start_time": float(i * 10),
                "end_time": float((i + 1) * 10),
                "text": f"Segment text {i}",
                "speaker_label": "SPEAKER_00",
            }
            for i in range(5)
        ]
        post, segs = _seed_post(
            title="Default Episode",
            description="Testing default chunking",
            segments_data=segments_data,
        )

        classifier = AdClassifier(config=config, db_session=db.session)
        system_prompt = Path(DEFAULT_SYSTEM_PROMPT_PATH).read_text(encoding="utf-8")
        user_template = Template(
            Path(DEFAULT_USER_PROMPT_TEMPLATE_PATH).read_text(encoding="utf-8")
        )

        # Compute expected chunk prompts directly via main's existing generator
        expected_prompt_chunk1 = classifier._generate_user_prompt(
            current_chunk_db_segments=segs[:3],
            all_transcript_segments=segs,
            post=post,
            user_prompt_template=user_template,
            includes_start=True,
            includes_end=False,
        )
        expected_prompt_chunk2 = classifier._generate_user_prompt(
            current_chunk_db_segments=segs[2:5],
            all_transcript_segments=segs,
            post=post,
            user_prompt_template=user_template,
            includes_start=False,
            includes_end=True,
        )

        captured_calls: list[dict[str, Any]] = []

        def fake_complete(completion_args: dict[str, Any], **_kwargs: Any) -> Any:
            captured_calls.append(dict(completion_args))
            return _make_litellm_response('{"ad_segments": []}')

        with patch(
            "podcast_processor.ad_classifier.call_litellm_with_tier_retry",
            side_effect=fake_complete,
        ):
            classifier.classify(
                transcript_segments=segs,
                system_prompt=system_prompt,
                user_prompt_template=user_template,
                post=post,
            )

        assert len(captured_calls) == 2
        assert captured_calls[0]["model"] == config.llm_model
        assert captured_calls[0]["response_format"] == {"type": "json_object"}
        assert captured_calls[0]["messages"] == [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": expected_prompt_chunk1},
        ]
        assert captured_calls[1]["messages"] == [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": expected_prompt_chunk2},
        ]

        model_calls = (
            db.session.query(ModelCall)
            .filter_by(post_id=post.id)
            .order_by(ModelCall.first_segment_sequence_num)
            .all()
        )
        assert [
            (mc.first_segment_sequence_num, mc.last_segment_sequence_num, mc.model_name)
            for mc in model_calls
        ] == [(0, 2, config.llm_model), (2, 4, config.llm_model)]


def test_spans_mode_end_to_end_enriched_golden_prompt_and_model_override(
    app: Any,
) -> None:
    inputs = json.loads((GOLDEN_DIR / "inputs.json").read_text(encoding="utf-8"))
    with app.app_context():
        post, segs = _seed_post(
            title=inputs["post"]["title"],
            description=inputs["post"]["description"],
            segments_data=inputs["enriched_segments"],
            audio_data=inputs["audio_segments"],
        )

        config = _make_live_test_config()
        config.llm_model = "gemini/gemini-2.5-flash"
        config.classifier_model = "openai/gpt-5-mini"
        config.classifier_max_chunk_seconds = 7200
        config.classifier_chunk_overlap_seconds = 900
        config.classifier_output_format = "spans"
        config.enable_boundary_refinement = False
        config.output.min_confidence = 0.8

        classifier = AdClassifier(config=config, db_session=db.session)
        captured_args: list[dict[str, Any]] = []
        cost_models: list[str] = []

        def fake_complete(completion_args: dict[str, Any], **_kwargs: Any) -> Any:
            captured_args.append(dict(completion_args))
            return _make_litellm_response(
                json.dumps(
                    {
                        "ad_segments": [
                            {
                                "start_time": 10.0,
                                "end_time": 19.0,
                                "confidence": 0.95,
                                "reason": "sponsor read",
                            },
                            {
                                "start_time": 22.0,
                                "end_time": 26.5,
                                "confidence": 0.65,
                                "reason": "transition",
                            },
                        ]
                    }
                )
            )

        def fake_cost(**kwargs: Any) -> float:
            cost_models.append(kwargs["model_name"])
            return 0.0012

        with (
            patch(
                "podcast_processor.ad_classifier.model_supports_structured_outputs",
                return_value=True,
            ),
            patch(
                "podcast_processor.ad_classifier.call_litellm_with_tier_retry",
                side_effect=fake_complete,
            ),
            patch(
                "podcast_processor.llm_model_call_utils.compute_estimated_cost_usd",
                side_effect=fake_cost,
            ),
        ):
            classifier.classify(
                transcript_segments=segs,
                system_prompt="ignored-offsets-system",
                user_prompt_template=Template("ignored-offsets-user"),
                post=post,
            )

        assert len(captured_args) == 1
        assert captured_args[0]["model"] == "openai/gpt-5-mini"
        assert captured_args[0]["response_format"] is OneShotResponse
        assert captured_args[0]["messages"] == [
            {
                "role": "system",
                "content": (GOLDEN_DIR / "enriched_system_prompt.txt").read_text(
                    encoding="utf-8"
                ),
            },
            {
                "role": "user",
                "content": (GOLDEN_DIR / "enriched_user_prompt.txt").read_text(
                    encoding="utf-8"
                ),
            },
        ]
        assert cost_models == ["openai/gpt-5-mini"]

        model_calls = db.session.query(ModelCall).filter_by(post_id=post.id).all()
        assert len(model_calls) == 1
        assert model_calls[0].model_name == "openai/gpt-5-mini"
        assert model_calls[0].status == "success"

        idents = (
            db.session.query(Identification)
            .join(TranscriptSegment)
            .filter(TranscriptSegment.post_id == post.id)
            .order_by(TranscriptSegment.sequence_num)
            .all()
        )
        assert [
            (i.transcript_segment.sequence_num, i.label, i.confidence) for i in idents
        ] == [
            (1, "ad", 0.95),
            (2, "ad_candidate", 0.65),
        ]


def test_spans_mode_csv_fallback_and_json_mode_when_structured_unsupported(
    app: Any,
) -> None:
    inputs = json.loads((GOLDEN_DIR / "inputs.json").read_text(encoding="utf-8"))
    with app.app_context():
        post, segs = _seed_post(
            title=inputs["post"]["title"],
            description=inputs["post"]["description"],
            segments_data=inputs["csv_segments"],
            audio_data=[],
        )

        config = _make_live_test_config()
        config.classifier_max_chunk_seconds = 7200
        config.classifier_chunk_overlap_seconds = 900
        config.classifier_output_format = "spans"
        config.enable_boundary_refinement = False

        classifier = AdClassifier(config=config, db_session=db.session)
        captured_args: list[dict[str, Any]] = []

        def fake_complete(completion_args: dict[str, Any], **_kwargs: Any) -> Any:
            captured_args.append(dict(completion_args))
            return _make_litellm_response('{"ad_segments": []}')

        with (
            patch(
                "podcast_processor.ad_classifier.model_supports_structured_outputs",
                return_value=False,
            ),
            patch(
                "podcast_processor.ad_classifier.call_litellm_with_tier_retry",
                side_effect=fake_complete,
            ),
        ):
            classifier.classify(
                transcript_segments=segs,
                system_prompt="ignored",
                user_prompt_template=Template("ignored"),
                post=post,
            )

        assert len(captured_args) == 1
        assert captured_args[0]["response_format"] == {"type": "json_object"}
        assert captured_args[0]["messages"] == [
            {
                "role": "system",
                "content": (GOLDEN_DIR / "csv_system_prompt.txt").read_text(
                    encoding="utf-8"
                ),
            },
            {
                "role": "user",
                "content": (GOLDEN_DIR / "csv_user_prompt_single.txt").read_text(
                    encoding="utf-8"
                ),
            },
        ]


def test_duration_chunk_shrinks_on_tpm_and_token_limits_and_dedupes_spans(
    app: Any,
) -> None:
    with app.app_context():
        segments_data = [
            {
                "sequence_num": i,
                "start_time": float(i * 10),
                "end_time": float((i + 1) * 10),
                "text": f"Line {i} content " + ("x" * 240),
            }
            for i in range(6)
        ]
        post, segs = _seed_post(
            title="Long Token Episode",
            description="Tests shrink fallback",
            segments_data=segments_data,
        )

        config = _make_live_test_config()
        config.classifier_max_chunk_seconds = 7200
        config.classifier_chunk_overlap_seconds = 900
        config.classifier_output_format = "spans"
        config.enable_boundary_refinement = False
        config.output.min_confidence = 0.7

        classifier = AdClassifier(config=config, db_session=db.session)
        call_count = 0

        def fake_complete(completion_args: dict[str, Any], **_kwargs: Any) -> Any:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise LLMRequestTooLargeError(limit=1350, requested=1800)
            if call_count == 2:
                return _make_litellm_response(
                    '{"ad_segments": [{"start_time": 10.0, "end_time": 25.0, "confidence": 0.75}]}'
                )
            return _make_litellm_response(
                '{"ad_segments": [{"start_time": 20.0, "end_time": 30.0, "confidence": 0.92}]}'
            )

        with (
            patch(
                "podcast_processor.ad_classifier.model_supports_structured_outputs",
                return_value=True,
            ),
            patch(
                "podcast_processor.ad_classifier.call_litellm_with_tier_retry",
                side_effect=fake_complete,
            ),
        ):
            classifier.classify(
                transcript_segments=segs,
                system_prompt="ignored",
                user_prompt_template=Template("ignored"),
                post=post,
            )

        # First call rejected for TPM -> shrunk -> multiple sub-chunks executed and merged!
        assert call_count >= 3
        idents = (
            db.session.query(Identification)
            .join(TranscriptSegment)
            .filter(TranscriptSegment.post_id == post.id)
            .order_by(TranscriptSegment.sequence_num)
            .all()
        )
        # Merged span [10.0, 30.0) with max confidence 0.92 covers segments 1 (mid=15) and 2 (mid=25).
        assert [
            (i.transcript_segment.sequence_num, i.label, i.confidence) for i in idents
        ] == [(1, "ad", 0.92), (2, "ad", 0.92)]


def test_duration_chunk_shrinks_on_output_truncation(app: Any) -> None:
    with app.app_context():
        segments_data = [
            {
                "sequence_num": i,
                "start_time": float(i * 10),
                "end_time": float((i + 1) * 10),
                "text": f"Segment {i}",
            }
            for i in range(4)
        ]
        post, segs = _seed_post(
            title="Truncated Episode",
            description="Tests output truncation shrink",
            segments_data=segments_data,
        )

        config = create_standard_test_config()
        config.classifier_max_chunk_seconds = 7200
        config.classifier_output_format = "spans"
        config.enable_boundary_refinement = False

        classifier = AdClassifier(config=config, db_session=db.session)
        call_ranges: list[tuple[int, int]] = []

        orig_process = classifier._process_spans_chunk

        def spy_process(**kwargs: Any) -> Any:
            chunk = kwargs["chunk_segments"]
            call_ranges.append((chunk[0].sequence_num, chunk[-1].sequence_num))
            if len(call_ranges) == 1:
                raise ClassificationOutputTruncatedError("length")
            return (
                ModelCall(
                    id=1,
                    post_id=post.id,
                    model_name=config.llm_model,
                    prompt="p",
                    first_segment_sequence_num=chunk[0].sequence_num,
                    last_segment_sequence_num=chunk[-1].sequence_num,
                    status="success",
                ),
                [],
            )

        with patch.object(classifier, "_process_spans_chunk", side_effect=spy_process):
            classifier.classify(
                transcript_segments=segs,
                system_prompt="ignored",
                user_prompt_template=Template("ignored"),
                post=post,
            )

        assert orig_process is not None
        assert call_ranges == [(0, 3), (0, 1), (2, 3)]


# ---------------------------------------------------------------------------
# 5. Config store + env-authoritative overlay tests
# ---------------------------------------------------------------------------


def test_classifier_settings_db_roundtrip_and_env_overrides(
    app: Any, monkeypatch: Any
) -> None:
    with app.app_context():
        app.config["PODLY_APP_ROLE"] = "writer"
        ensure_defaults()
        combined = read_combined()
        assert combined["llm"]["classifier_max_chunk_seconds"] is None
        assert combined["llm"]["classifier_chunk_overlap_seconds"] == 0
        assert combined["llm"]["classifier_output_format"] == "offsets"
        assert combined["llm"]["classifier_model"] is None

        updated = update_combined(
            {
                "llm": {
                    "classifier_max_chunk_seconds": 7200,
                    "classifier_chunk_overlap_seconds": 900,
                    "classifier_output_format": "spans",
                    "classifier_model": "openai/gpt-5-mini",
                }
            }
        )
        assert updated["llm"]["classifier_max_chunk_seconds"] == 7200
        assert updated["llm"]["classifier_chunk_overlap_seconds"] == 900
        assert updated["llm"]["classifier_output_format"] == "spans"
        assert updated["llm"]["classifier_model"] == "openai/gpt-5-mini"

        cfg = to_pydantic_config()
        assert cfg.classifier_max_chunk_seconds == 7200
        assert cfg.classifier_chunk_overlap_seconds == 900
        assert cfg.classifier_output_format == "spans"
        assert cfg.classifier_model == "openai/gpt-5-mini"

        monkeypatch.setenv("CLASSIFIER_MAX_CHUNK_SECONDS", "3600")
        monkeypatch.setenv("CLASSIFIER_CHUNK_OVERLAP_SECONDS", "300")
        monkeypatch.setenv("CLASSIFIER_OUTPUT_FORMAT", "offsets")
        monkeypatch.setenv("CLASSIFIER_MODEL", "openai/gpt-5")

        _apply_top_level_env_overrides(cfg)
        assert cfg.classifier_max_chunk_seconds == 3600
        assert cfg.classifier_chunk_overlap_seconds == 300
        assert cfg.classifier_output_format == "offsets"
        assert cfg.classifier_model == "openai/gpt-5"

        meta = _build_env_override_metadata(updated)
        assert meta["llm.classifier_max_chunk_seconds"]["read_only"] is True
        assert meta["llm.classifier_chunk_overlap_seconds"]["read_only"] is True
        assert meta["llm.classifier_output_format"]["read_only"] is True
        assert meta["llm.classifier_model"]["read_only"] is True

        cleaned, stripped = _strip_env_overridden_fields(
            {
                "llm": {
                    "classifier_max_chunk_seconds": 1200,
                    "classifier_chunk_overlap_seconds": 60,
                    "classifier_output_format": "spans",
                    "classifier_model": "other",
                }
            }
        )
        assert cleaned["llm"] == {}
        assert set(stripped) == {
            "llm.classifier_max_chunk_seconds",
            "llm.classifier_chunk_overlap_seconds",
            "llm.classifier_output_format",
            "llm.classifier_model",
        }


def test_classifier_api_key_completion_args_and_never_logged(
    app: Any, caplog: Any
) -> None:
    secret_key = "sk-classifier-super-secret-value-9876"
    with app.app_context():
        post, segs = _seed_post(
            title="Key Test Episode",
            description="Verifies classifier_api_key forwarding and non-logging",
            segments_data=[
                {
                    "sequence_num": 0,
                    "start_time": 0.0,
                    "end_time": 10.0,
                    "text": "Hello world",
                }
            ],
        )

        # 1) Unset: completion_args must NOT contain api_key (byte-identical)
        cfg_unset = _make_live_test_config()
        cfg_unset.classifier_api_key = None
        clf_unset = AdClassifier(config=cfg_unset, db_session=db.session)
        mc_unset = ModelCall(
            id=1,
            post_id=post.id,
            model_name=cfg_unset.llm_model,
            prompt="hello",
            first_segment_sequence_num=0,
            last_segment_sequence_num=0,
            status="pending",
        )
        args_unset = clf_unset._prepare_api_call(mc_unset, "sys")
        assert args_unset is not None
        assert "api_key" not in args_unset

        # 2) Set: api_key passed explicitly and never appears in logs
        cfg_set = _make_live_test_config()
        cfg_set.llm_model = "gemini/gemini-2.5-flash"
        cfg_set.classifier_model = "openai/gpt-5-mini"
        cfg_set.classifier_api_key = secret_key
        cfg_set.classifier_max_chunk_seconds = 7200
        cfg_set.classifier_output_format = "spans"
        cfg_set.enable_boundary_refinement = False

        assert cfg_set.redacted().classifier_api_key == "XXXXXXXXXX"

        clf_set = AdClassifier(config=cfg_set, db_session=db.session)
        captured_args: list[dict[str, Any]] = []

        def fake_complete(completion_args: dict[str, Any], **_kwargs: Any) -> Any:
            captured_args.append(dict(completion_args))
            return _make_litellm_response('{"ad_segments": []}')

        caplog.clear()
        with (
            caplog.at_level("DEBUG"),
            patch(
                "podcast_processor.ad_classifier.model_supports_structured_outputs",
                return_value=True,
            ),
            patch(
                "podcast_processor.ad_classifier.call_litellm_with_tier_retry",
                side_effect=fake_complete,
            ),
        ):
            clf_set.classify(
                transcript_segments=segs,
                system_prompt="ignored",
                user_prompt_template=Template("ignored"),
                post=post,
            )

        assert len(captured_args) == 1
        assert captured_args[0]["api_key"] == secret_key
        assert captured_args[0]["model"] == "openai/gpt-5-mini"
        assert secret_key not in caplog.text


def test_classifier_api_key_masked_in_config_api_and_env_overrides(
    app: Any, monkeypatch: Any
) -> None:
    db_secret = "sk-db-classifier-secret-1111"
    env_secret = "sk-env-classifier-secret-2222"
    with app.app_context():
        app.config["PODLY_APP_ROLE"] = "writer"
        ensure_defaults()
        update_combined({"llm": {"classifier_api_key": db_secret}})
        # Empty update must preserve stored secret (matching llm_api_key)
        combined = update_combined({"llm": {"classifier_api_key": ""}})
        assert combined["llm"]["classifier_api_key"] == db_secret

        sanitized = _sanitize_config_for_client(combined)
        assert "classifier_api_key" not in sanitized["llm"]
        assert sanitized["llm"]["classifier_api_key_preview"] == "sk-d...1111"
        assert db_secret not in json.dumps(sanitized)

        cfg = to_pydantic_config()
        assert cfg.classifier_api_key == db_secret

        monkeypatch.setenv("CLASSIFIER_API_KEY", env_secret)
        _apply_top_level_env_overrides(cfg)
        assert cfg.classifier_api_key == env_secret

        meta = _build_env_override_metadata(combined)
        entry = meta["llm.classifier_api_key"]
        assert entry["env_var"] == "CLASSIFIER_API_KEY"
        assert entry["read_only"] is True
        assert entry["is_secret"] is True
        assert entry["value_preview"] == "sk-e...2222"
        assert "value" not in entry
        assert env_secret not in json.dumps(meta)

        cleaned, stripped = _strip_env_overridden_fields(
            {"llm": {"classifier_api_key": "sk-attempted-overwrite"}}
        )
        assert cleaned["llm"] == {}
        assert stripped == ["llm.classifier_api_key"]
