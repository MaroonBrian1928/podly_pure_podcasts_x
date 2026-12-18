from collections.abc import Generator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask
from jinja2 import Template
from litellm.exceptions import InternalServerError
from litellm.types.utils import Choices

from app.extensions import db
from app.models import (
    AudioSegment,
    Feed,
    Identification,
    ModelCall,
    Post,
    TranscriptSegment,
)
from app.writer.client import writer_client
from podcast_processor.ad_classifier import AdClassifier, ClassifyParams
from podcast_processor.llm_model_call_utils import LLMRequestTooLargeError
from podcast_processor.model_output import (
    AdSegmentPrediction,
    AdSegmentPredictionList,
)
from shared.config import Config
from shared.test_utils import create_standard_test_config


@pytest.fixture
def app() -> Generator[Flask]:
    """Create and configure a Flask app for testing."""
    app = Flask(__name__)
    app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///:memory:"
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

    with app.app_context():
        db.init_app(app)
        db.create_all()
        yield app


@pytest.fixture
def test_config() -> Config:
    return create_standard_test_config()


@pytest.fixture
def mock_db_session() -> MagicMock:
    """Create a mock database session"""
    mock_session = MagicMock()
    mock_session.add = MagicMock()
    mock_session.add_all = MagicMock()
    mock_session.commit = MagicMock()
    mock_session.rollback = MagicMock()
    return mock_session


@pytest.fixture
def test_classifier(test_config: Config) -> AdClassifier:
    """Create an AdClassifier with default dependencies"""
    return AdClassifier(config=test_config)


@pytest.fixture
def test_classifier_with_mocks(
    test_config: Config, mock_db_session: MagicMock
) -> AdClassifier:
    """Create an AdClassifier with mock dependencies"""
    mock_model_call_query = MagicMock()
    mock_identification_query = MagicMock()

    return AdClassifier(
        config=test_config,
        model_call_query=mock_model_call_query,
        identification_query=mock_identification_query,
        db_session=mock_db_session,
    )


def test_call_model(test_config: Config, app: Flask) -> None:
    """Test the _call_model method with mocked litellm"""
    with app.app_context():
        classifier = AdClassifier(config=test_config, db_session=db.session)

        # Create and persist a ModelCall row (writer_client local fallback updates by id)
        dummy_model_call = ModelCall(
            post_id=0,
            model_name=test_config.llm_model,
            prompt="test prompt",
            first_segment_sequence_num=0,
            last_segment_sequence_num=0,
            status="pending",
        )
        db.session.add(dummy_model_call)
        db.session.commit()

        # Create a mock message and choice directly
        mock_message = MagicMock()
        mock_message.content = "test response"

        mock_choice = MagicMock(spec=Choices)
        mock_choice.message = mock_message

        mock_response = MagicMock()
        mock_response.choices = [mock_choice]

        # Patch the litellm.completion function for this test
        with patch("litellm.completion", return_value=mock_response):
            # Call the method
            response = classifier._call_model(
                model_call_obj=dummy_model_call,
                system_prompt="test system prompt",
            )

            # Verify response
            assert response == "test response"
            refreshed = db.session.get(ModelCall, dummy_model_call.id)
            assert refreshed is not None
            assert refreshed.status == "success"
            assert refreshed.response == "test response"


def test_call_model_persists_token_usage(test_config: Config, app: Flask) -> None:
    """A successful LLM call should persist prompt/completion/total tokens on
    the ModelCall row so the debug modal can display them alongside service tier.
    """
    with app.app_context():
        classifier = AdClassifier(config=test_config, db_session=db.session)

        dummy_model_call = ModelCall(
            post_id=0,
            model_name=test_config.llm_model,
            prompt="test prompt",
            first_segment_sequence_num=0,
            last_segment_sequence_num=0,
            status="pending",
        )
        db.session.add(dummy_model_call)
        db.session.commit()

        mock_message = MagicMock()
        mock_message.content = "ok"
        mock_choice = MagicMock(spec=Choices)
        mock_choice.message = mock_message
        mock_response = MagicMock()
        mock_response.choices = [mock_choice]
        # LiteLLM exposes cached prompt hits under
        # usage.prompt_tokens_details.cached_tokens.
        mock_response.usage = SimpleNamespace(
            prompt_tokens=120,
            prompt_tokens_details=SimpleNamespace(cached_tokens=30),
            completion_tokens=45,
            total_tokens=165,
        )

        with patch("litellm.completion", return_value=mock_response):
            classifier._call_model(
                model_call_obj=dummy_model_call,
                system_prompt="sys",
            )

        refreshed = db.session.get(ModelCall, dummy_model_call.id)
        assert refreshed is not None
        assert refreshed.status == "success"
        assert refreshed.prompt_tokens == 120
        assert refreshed.cached_prompt_tokens == 30
        assert refreshed.completion_tokens == 45
        assert refreshed.total_tokens == 165


def test_call_model_retry_on_internal_error(test_config: Config, app: Flask) -> None:
    """Test that _call_model retries on InternalServerError"""
    with app.app_context():
        classifier = AdClassifier(config=test_config, db_session=db.session)

        dummy_model_call = ModelCall(
            post_id=0,
            model_name=test_config.llm_model,
            prompt="test prompt",
            first_segment_sequence_num=0,
            last_segment_sequence_num=0,
            status="pending",
        )
        db.session.add(dummy_model_call)
        db.session.commit()

        # Create a mock message and choice directly
        mock_message = MagicMock()
        mock_message.content = "test response"

        mock_choice = MagicMock(spec=Choices)
        mock_choice.message = mock_message

        mock_response = MagicMock()
        mock_response.choices = [mock_choice]

        # First call fails, second succeeds
        mock_completion_side_effects = [
            InternalServerError(
                message="test error",
                llm_provider="test_provider",
                model="test_model",
            ),
            mock_response,
        ]

        # Patch time.sleep to avoid waiting during tests
        with (
            patch("time.sleep"),
            patch(
                "litellm.completion", side_effect=mock_completion_side_effects
            ) as mocked_completion,
        ):
            response = classifier._call_model(
                model_call_obj=dummy_model_call,
                system_prompt="test system prompt",
            )

            assert response == "test response"
            assert mocked_completion.call_count == 2
            refreshed = db.session.get(ModelCall, dummy_model_call.id)
            assert refreshed is not None
            assert refreshed.status == "success"
            assert refreshed.response == "test response"
            assert refreshed.retry_attempts == 2


def test_prepare_api_call_caps_openai_output_tokens(
    test_config: Config, app: Flask, monkeypatch: pytest.MonkeyPatch
) -> None:
    with app.app_context():
        test_config.llm_model = "gpt-5.6-luna"
        test_config.openai_max_tokens = 948_576
        classifier = AdClassifier(config=test_config)
        model_call = ModelCall(model_name=test_config.llm_model, prompt="classify")

        monkeypatch.setattr(
            "litellm.get_model_info",
            lambda _model: {"max_output_tokens": 128_000},
        )

        args = classifier._prepare_api_call(model_call, "system")

        assert args is not None
        assert args["max_completion_tokens"] == 128_000
        assert "max_tokens" not in args


def test_exhausted_flex_cycle_uses_gradually_increasing_outer_backoff(
    test_config: Config, app: Flask
) -> None:
    with app.app_context():
        test_config.llm_model = "gpt-5.6-luna"
        test_config.llm_service_tier = "flex"
        classifier = AdClassifier(config=test_config, db_session=db.session)
        model_call = ModelCall(
            post_id=0,
            model_name=test_config.llm_model,
            prompt="test prompt",
            first_segment_sequence_num=0,
            last_segment_sequence_num=0,
            status="pending",
        )
        db.session.add(model_call)
        db.session.commit()

        with (
            patch.object(
                classifier,
                "_prepare_api_call",
                return_value={
                    "model": test_config.llm_model,
                    "service_tier": "flex",
                },
            ),
            patch(
                "podcast_processor.ad_classifier.call_litellm_with_tier_retry",
                side_effect=RuntimeError("429 resource unavailable"),
            ) as retry_mock,
            patch("time.sleep") as sleep_mock,
        ):
            with pytest.raises(RuntimeError, match="429 resource unavailable"):
                classifier._call_model(model_call, "system", max_retries=5)

        assert retry_mock.call_count == 5
        assert [call.args[0] for call in sleep_mock.call_args_list] == [
            30,
            60,
            120,
            240,
        ]
        db.session.refresh(model_call)
        assert model_call.status == "failed_retries"
        assert model_call.retry_attempts == 5


def test_call_model_marks_retrying_during_backoff(
    test_config: Config, app: Flask
) -> None:
    """During retryable-error backoff the ModelCall row should reflect
    `status="retrying"` (with attempt-annotated error_message) instead of
    sitting silently at `pending`. Regression test for the user-visible
    "stuck at pending while we're actually mid-retry" UX issue.
    """
    with app.app_context():
        classifier = AdClassifier(config=test_config, db_session=db.session)

        dummy_model_call = ModelCall(
            post_id=0,
            model_name=test_config.llm_model,
            prompt="test prompt",
            first_segment_sequence_num=0,
            last_segment_sequence_num=0,
            status="pending",
        )
        db.session.add(dummy_model_call)
        db.session.commit()

        success_message = MagicMock()
        success_message.content = "ok"
        success_choice = MagicMock(spec=Choices)
        success_choice.message = success_message
        success_response = MagicMock()
        success_response.choices = [success_choice]

        side_effects = [
            InternalServerError(
                message="503 service unavailable",
                llm_provider="gemini",
                model="gemini-3-flash-preview",
            ),
            success_response,
        ]

        captured_statuses: list[str | None] = []
        original_update = writer_client.update

        def capture_update(
            model_name: str, model_id: int, fields: dict, wait: bool = True
        ):
            if (
                model_name == "ModelCall"
                and "error_message" in fields
                and fields.get("status") == "retrying"
            ):
                captured_statuses.append(fields.get("error_message"))
            return original_update(model_name, model_id, fields, wait=wait)

        with (
            patch("time.sleep"),
            patch("litellm.completion", side_effect=side_effects),
            patch.object(writer_client, "update", side_effect=capture_update),
        ):
            response = classifier._call_model(
                model_call_obj=dummy_model_call,
                system_prompt="sys",
            )

        assert response == "ok"
        # At least one retrying transition was persisted with an attempt-annotated
        # message like "Retrying (1/5): 503 service unavailable".
        assert captured_statuses, (
            "expected status=retrying update during backoff; got none"
        )
        first = captured_statuses[0] or ""
        assert "Retrying" in first
        assert "503" in first or "service unavailable" in first.lower()
        # Final row must reflect terminal success, not retrying.
        db.session.refresh(dummy_model_call)
        assert dummy_model_call.status == "success"


def test_perform_llm_call_reraises_permanent_failure(
    test_config: Config, app: Flask
) -> None:
    """A non-retryable LLM failure must escape `_perform_llm_call` so the
    enclosing classify run fails the job. Previously it was swallowed with
    a log line, which produced zero-ad runs marked successful when e.g.
    litellm rejected an unsupported param.
    """
    with app.app_context():
        classifier = AdClassifier(config=test_config, db_session=db.session)
        # Skip the TestWhisperConfig short-circuit so _call_model runs.
        classifier.config.whisper = MagicMock()

        dummy_model_call = ModelCall(
            post_id=0,
            model_name="gemini/some-model",
            prompt="test prompt",
            first_segment_sequence_num=0,
            last_segment_sequence_num=0,
            status="pending",
        )
        db.session.add(dummy_model_call)
        db.session.commit()

        # ValueError isn't in the retryable set, so _call_model re-raises.
        with patch(
            "litellm.completion",
            side_effect=ValueError("UnsupportedParamsError: service_tier"),
        ):
            with pytest.raises(ValueError, match="UnsupportedParamsError"):
                classifier._perform_llm_call(
                    model_call=dummy_model_call,
                    system_prompt="sys",
                )

        refreshed = db.session.get(ModelCall, dummy_model_call.id)
        assert refreshed is not None
        assert refreshed.status == "failed_permanent"


def test_process_chunk(test_config: Config, app: Flask) -> None:
    """Test processing a chunk of transcript segments"""
    with app.app_context():
        # Create mocks
        mock_db_session = MagicMock()
        mock_model_call_query = MagicMock()

        # Create the classifier with our mocks
        classifier = AdClassifier(
            config=test_config,
            model_call_query=mock_model_call_query,
            db_session=mock_db_session,
        )

        # Create test data
        post = Post(id=1, title="Test Post")
        segments = [
            TranscriptSegment(
                id=1,
                post_id=1,
                sequence_num=0,
                start_time=0.0,
                end_time=10.0,
                text="Test segment 1",
            ),
            TranscriptSegment(
                id=2,
                post_id=1,
                sequence_num=1,
                start_time=10.0,
                end_time=20.0,
                text="Test segment 2",
            ),
        ]

        # Create a proper Jinja2 Template object
        user_template = Template("Test template: {{ podcast_title }}")

        user_prompt = classifier._generate_user_prompt(
            current_chunk_db_segments=segments,
            all_transcript_segments=segments,
            post=post,
            user_prompt_template=user_template,
            includes_start=True,
            includes_end=True,
        )

        # Create an actual ModelCall instance instead of a MagicMock
        model_call = ModelCall(
            post_id=1,
            model_name=test_config.llm_model,
            # A stored success is reused only for the same prompt.
            prompt=user_prompt,
            first_segment_sequence_num=0,
            last_segment_sequence_num=1,
            status="success",
            response='{"ad_segments": []}',
        )

        # Use patch.multiple to mock multiple methods with a single context manager
        mock_get_model_call = MagicMock(return_value=model_call)
        mock_process_response = MagicMock(return_value=segments)

        with patch.multiple(
            classifier,
            _get_or_create_model_call=mock_get_model_call,
            _process_successful_response=mock_process_response,
        ):
            result = classifier._process_chunk(
                chunk_segments=segments,
                system_prompt="test system prompt",
                post=post,
                user_prompt_str=user_prompt,
            )

            mock_get_model_call.assert_called_once()
            mock_process_response.assert_called_once()
            assert result == segments


def test_generate_user_prompt_includes_optional_speaker_hints(
    test_classifier_with_mocks: AdClassifier,
) -> None:
    classifier = test_classifier_with_mocks
    post = Post(id=1, title="Test Post")
    segments = [
        TranscriptSegment(
            id=1,
            post_id=1,
            sequence_num=0,
            start_time=0.0,
            end_time=10.0,
            text="Host intro",
            speaker_label="SPEAKER_00",
        ),
        TranscriptSegment(
            id=2,
            post_id=1,
            sequence_num=1,
            start_time=10.0,
            end_time=20.0,
            text="Promo read",
            speaker_label="SPEAKER_01",
        ),
        TranscriptSegment(
            id=3,
            post_id=1,
            sequence_num=2,
            start_time=20.0,
            end_time=30.0,
            text="Back to the show",
            speaker_label="SPEAKER_00",
        ),
    ]

    user_prompt = classifier._generate_user_prompt(
        current_chunk_db_segments=segments,
        all_transcript_segments=segments,
        post=post,
        user_prompt_template=Template("{{ speaker_context }}\n{{ transcript }}"),
        includes_start=False,
        includes_end=False,
    )

    assert "Speaker context:" in user_prompt
    assert "SPEAKER_00" in user_prompt
    assert "SPEAKER_01" in user_prompt
    assert "[0.0][speaker=SPEAKER_00] Host intro" in user_prompt


def test_generate_user_prompt_omits_speaker_hints_when_labels_missing(
    test_classifier_with_mocks: AdClassifier,
) -> None:
    classifier = test_classifier_with_mocks
    post = Post(id=1, title="Test Post")
    segments = [
        TranscriptSegment(
            id=1,
            post_id=1,
            sequence_num=0,
            start_time=0.0,
            end_time=10.0,
            text="Host intro",
        ),
    ]

    user_prompt = classifier._generate_user_prompt(
        current_chunk_db_segments=segments,
        all_transcript_segments=segments,
        post=post,
        user_prompt_template=Template("{{ speaker_context }}\n{{ transcript }}"),
        includes_start=False,
        includes_end=False,
    )

    assert "Speaker context:" not in user_prompt
    assert "[0.0] Host intro" in user_prompt


def test_generate_user_prompt_includes_ina_audio_markers(
    test_config: Config,
    app: Flask,
) -> None:
    with app.app_context():
        classifier = AdClassifier(config=test_config, db_session=db.session)

        feed = Feed(title="Prompt Feed", rss_url="https://example.com/feed.xml")
        db.session.add(feed)
        db.session.commit()

        post = Post(
            feed_id=feed.id,
            guid="prompt-audio-guid",
            title="Prompt Audio Episode",
            download_url="https://example.com/audio.mp3",
        )
        db.session.add(post)
        db.session.commit()

        db.session.add_all(
            [
                AudioSegment(
                    post_id=post.id,
                    start_time=27.4,
                    end_time=39.0,
                    label="music",
                ),
                AudioSegment(
                    post_id=post.id,
                    start_time=39.0,
                    end_time=40.2,
                    label="noEnergy",
                ),
            ]
        )
        db.session.commit()

        segments = [
            TranscriptSegment(
                id=1,
                post_id=post.id,
                sequence_num=8,
                start_time=27.3,
                end_time=29.0,
                text="No such thing.",
                speaker_label="SPEAKER_01",
            ),
            TranscriptSegment(
                id=2,
                post_id=post.id,
                sequence_num=9,
                start_time=40.3,
                end_time=41.6,
                text="This is an iHeart Podcast.",
                speaker_label="SPEAKER_12",
            ),
        ]

        user_prompt = classifier._generate_user_prompt(
            current_chunk_db_segments=segments,
            all_transcript_segments=segments,
            post=post,
            user_prompt_template=Template("{{ transcript }}"),
            includes_start=False,
            includes_end=False,
        )

    assert "[27.4] [MUSIC] (11.6s)" in user_prompt
    assert "[39.0] [NOENERGY] (1.2s)" in user_prompt
    assert "[40.3][speaker=SPEAKER_12]" in user_prompt
    assert "This is an iHeart Podcast." in user_prompt


def test_compute_next_overlap_segments_includes_context(
    test_classifier_with_mocks: AdClassifier,
) -> None:
    classifier = test_classifier_with_mocks
    segments = [
        TranscriptSegment(
            id=i + 1,
            post_id=1,
            sequence_num=i,
            start_time=float(i),
            end_time=float(i + 1),
            text=f"Segment {i}",
        )
        for i in range(6)
    ]

    identified_segments = [segments[2], segments[3], segments[4]]

    result = classifier._compute_next_overlap_segments(
        chunk_segments=segments,
        identified_segments=identified_segments,
        max_overlap_segments=6,
    )

    assert [seg.sequence_num for seg in result] == [0, 1, 2, 3, 4, 5]


def test_compute_next_overlap_segments_respects_cap(
    test_classifier_with_mocks: AdClassifier,
) -> None:
    classifier = test_classifier_with_mocks
    segments = [
        TranscriptSegment(
            id=i + 1,
            post_id=1,
            sequence_num=i,
            start_time=float(i),
            end_time=float(i + 1),
            text=f"Segment {i}",
        )
        for i in range(6)
    ]
    identified_segments = [segments[2], segments[3], segments[4]]

    result = classifier._compute_next_overlap_segments(
        chunk_segments=segments,
        identified_segments=identified_segments,
        max_overlap_segments=2,
    )

    assert [seg.sequence_num for seg in result] == [4, 5]


def test_compute_next_overlap_segments_baseline_overlap_without_ads(
    test_classifier_with_mocks: AdClassifier,
) -> None:
    classifier = test_classifier_with_mocks
    segments = [
        TranscriptSegment(
            id=i + 1,
            post_id=1,
            sequence_num=i,
            start_time=float(i),
            end_time=float(i + 1),
            text=f"Segment {i}",
        )
        for i in range(8)
    ]

    result = classifier._compute_next_overlap_segments(
        chunk_segments=segments, identified_segments=[], max_overlap_segments=4
    )

    assert [seg.sequence_num for seg in result] == [4, 5, 6, 7]


def test_create_identifications_skips_existing_ad_label(
    test_classifier_with_mocks: AdClassifier,
) -> None:
    classifier = test_classifier_with_mocks
    mock_query = classifier.identification_query
    mock_query.filter_by.return_value.first.return_value = MagicMock()

    segment = TranscriptSegment(
        id=1,
        post_id=1,
        sequence_num=0,
        start_time=0.0,
        end_time=10.0,
        text="Test segment",
    )
    prediction_list = AdSegmentPredictionList(
        ad_segments=[AdSegmentPrediction(segment_offset=0.0, confidence=0.9)]
    )
    model_call = ModelCall(
        post_id=1,
        model_name=classifier.config.llm_model,
        prompt="prompt",
        first_segment_sequence_num=0,
        last_segment_sequence_num=0,
    )

    created_count, matched_segments = classifier._create_identifications(
        prediction_list=prediction_list,
        current_chunk_db_segments=[segment],
        model_call=model_call,
    )

    assert created_count == 0
    assert matched_segments == [segment]
    cast(MagicMock, classifier.db_session.add).assert_not_called()


def test_build_chunk_payload_trims_for_token_limit(
    test_classifier_with_mocks: AdClassifier,
) -> None:
    classifier = test_classifier_with_mocks
    classifier.config.processing.num_segments_to_input_to_prompt = 3
    classifier.config.processing.max_overlap_segments = 5
    classifier.config.llm_max_input_tokens_per_call = 1000

    overlap_segments = [
        TranscriptSegment(
            id=1,
            post_id=1,
            sequence_num=0,
            start_time=0.0,
            end_time=1.0,
            text="Overlap",
        )
    ]
    remaining_segments = [
        TranscriptSegment(
            id=i + 2,
            post_id=1,
            sequence_num=i + 1,
            start_time=float(i + 1),
            end_time=float(i + 2),
            text=f"Segment {i + 1}",
        )
        for i in range(3)
    ]

    system_prompt = "System"
    template = Template("{{ transcript }}")

    with patch.object(
        classifier,
        "_validate_token_limit",
        side_effect=[False, True],
    ) as mock_validator:
        chunk_segments, user_prompt, consumed, trimmed = (
            classifier._build_chunk_payload(
                overlap_segments=overlap_segments,
                remaining_segments=remaining_segments,
                total_segments=overlap_segments + remaining_segments,
                post=Post(id=1, title="Test"),
                system_prompt=system_prompt,
                user_prompt_template=template,
                max_new_segments=3,
            )
        )

    assert trimmed is True
    assert consumed == 2
    assert len(chunk_segments) >= consumed
    assert mock_validator.call_count == 2
    assert user_prompt


def test_step_splits_chunk_after_provider_reports_oversized_input(
    test_classifier_with_mocks: AdClassifier,
) -> None:
    classifier = test_classifier_with_mocks
    segments = [
        TranscriptSegment(
            id=i + 1,
            post_id=1,
            sequence_num=i,
            start_time=float(i),
            end_time=float(i + 1),
            text=f"Segment {i}",
        )
        for i in range(10)
    ]
    params = ClassifyParams(
        system_prompt="system",
        user_prompt_template=Template("{{ transcript }}"),
        post=Post(id=1, title="Test"),
        num_segments_per_prompt=10,
        max_overlap_segments=0,
    )

    with (
        patch.object(
            classifier,
            "_process_chunk",
            side_effect=[
                LLMRequestTooLargeError(limit=200_000, requested=212_037),
                [],
            ],
        ) as process_chunk,
        patch.object(
            classifier,
            "_compute_next_overlap_segments",
            return_value=[],
        ),
    ):
        consumed, overlap = classifier._step(params, [], 0, segments)

    assert consumed == 8
    assert overlap == []
    assert process_chunk.call_count == 2
    assert classifier._adaptive_input_token_limit == 180_000


def test_adaptive_chunk_splitting_covers_every_segment_with_overlap(
    test_classifier_with_mocks: AdClassifier,
) -> None:
    classifier = test_classifier_with_mocks
    segments = [
        TranscriptSegment(
            id=i + 1,
            post_id=1,
            sequence_num=i,
            start_time=float(i),
            end_time=float(i + 1),
            text=f"Segment {i}",
        )
        for i in range(20)
    ]
    params = ClassifyParams(
        system_prompt="",
        user_prompt_template=Template("{{ transcript }}"),
        post=Post(id=1, title="Test"),
        num_segments_per_prompt=10,
        max_overlap_segments=2,
    )
    accepted_chunks: list[list[int]] = []
    call_count = 0

    def process_chunk(**kwargs: Any) -> list[TranscriptSegment]:
        nonlocal call_count
        call_count += 1
        chunk_segments = cast(list[TranscriptSegment], kwargs["chunk_segments"])
        if call_count == 1:
            raise LLMRequestTooLargeError(limit=100, requested=125)
        accepted_chunks.append([segment.sequence_num for segment in chunk_segments])
        return []

    def prompt_for_chunk(**kwargs: Any) -> str:
        chunk_segments = cast(
            list[TranscriptSegment], kwargs["current_chunk_db_segments"]
        )
        # The classifier's fallback estimator treats four characters as one
        # token, so each segment contributes exactly ten estimated tokens.
        return "x" * (len(chunk_segments) * 40)

    current_index = 0
    overlap: list[TranscriptSegment] = []
    consumed_ranges: list[int] = []
    with (
        patch.object(classifier, "_process_chunk", side_effect=process_chunk),
        patch.object(
            classifier,
            "_generate_user_prompt",
            side_effect=prompt_for_chunk,
        ),
    ):
        while current_index < len(segments):
            consumed, overlap = classifier._step(
                params,
                overlap,
                current_index,
                segments,
            )
            assert consumed > 0
            consumed_ranges.extend(range(current_index, current_index + consumed))
            current_index += consumed

    assert current_index == len(segments)
    assert consumed_ranges == list(range(len(segments)))
    assert set().union(*(set(chunk) for chunk in accepted_chunks)) == set(
        range(len(segments))
    )
    assert accepted_chunks == [
        list(range(0, 7)),
        list(range(5, 14)),
        list(range(12, 20)),
    ]


def _promo_test_segments() -> list[TranscriptSegment]:
    return [
        TranscriptSegment(
            id=seg_id,
            post_id=1,
            sequence_num=seg_id - 1,
            start_time=float((seg_id - 1) * 10),
            end_time=float(seg_id * 10),
            text=f"Segment {seg_id}",
        )
        for seg_id in (1, 2, 3)
    ]


def _inserted_categories(
    classifier: AdClassifier, feed: SimpleNamespace | None
) -> list[int]:
    classifier.db_session.get.return_value = SimpleNamespace(feed=feed)
    prediction_list = AdSegmentPredictionList(
        ad_segments=[
            AdSegmentPrediction(
                segment_offset=0.0, confidence=0.95, category="sponsor"
            ),
            AdSegmentPrediction(
                segment_offset=10.0, confidence=0.95, category="cross_promo"
            ),
            AdSegmentPrediction(
                segment_offset=20.0, confidence=0.95, category="self_promo"
            ),
        ]
    )
    model_call = ModelCall(
        id=7,
        post_id=1,
        model_name=classifier.config.llm_model,
        prompt="prompt",
        first_segment_sequence_num=0,
        last_segment_sequence_num=2,
    )
    with (
        patch.object(
            classifier, "_insert_identifications_batched", return_value=0
        ) as insert,
        patch.object(classifier, "_maybe_add_preroll_context", return_value=0),
        patch.object(classifier, "_segment_has_ad_identification", return_value=False),
    ):
        classifier._create_identifications(
            prediction_list=prediction_list,
            current_chunk_db_segments=_promo_test_segments(),
            model_call=model_call,
        )
    if not insert.called:
        return []
    return [
        row["transcript_segment_id"]
        for row in insert.call_args.args[0]
        if row["label"] == "ad"
    ]


def test_create_identifications_applies_global_promo_actions(
    test_classifier_with_mocks: AdClassifier,
) -> None:
    classifier = test_classifier_with_mocks
    classifier.config.self_promo_action = "keep"
    classifier.config.cross_promo_action = "cut"

    assert _inserted_categories(classifier, feed=None) == [1, 2]


def test_create_identifications_feed_promo_override_wins(
    test_classifier_with_mocks: AdClassifier,
) -> None:
    classifier = test_classifier_with_mocks
    classifier.config.self_promo_action = "keep"
    classifier.config.cross_promo_action = "cut"
    feed = SimpleNamespace(self_promo_action="cut", cross_promo_action="keep")

    assert _inserted_categories(classifier, feed=feed) == [1, 3]


def test_create_identifications_does_not_demote_by_excerpt_label(
    test_classifier_with_mocks: AdClassifier,
) -> None:
    classifier = test_classifier_with_mocks
    classifier.config.output.min_confidence = 0.8
    classifier.db_session.get.return_value = SimpleNamespace(feed=None)
    prediction_list = AdSegmentPredictionList.model_validate(
        {
            "ad_segments": [{"segment_offset": 0.0, "confidence": 0.98}],
            "content_type": "technical_discussion",
        }
    )
    model_call = ModelCall(
        id=7,
        post_id=1,
        model_name=classifier.config.llm_model,
        prompt="prompt",
        first_segment_sequence_num=0,
        last_segment_sequence_num=0,
    )
    with (
        patch.object(
            classifier, "_insert_identifications_batched", return_value=1
        ) as insert,
        patch.object(classifier, "_maybe_add_preroll_context", return_value=0),
        patch.object(classifier, "_segment_has_ad_identification", return_value=False),
    ):
        classifier._create_identifications(
            prediction_list=prediction_list,
            current_chunk_db_segments=_promo_test_segments()[:1],
            model_call=model_call,
        )

    assert insert.call_args.args[0][0]["confidence"] == 0.98


def test_generate_user_prompt_includes_feed_context_and_recent_sponsors(
    test_config: Config,
    app: Flask,
) -> None:
    with app.app_context():
        classifier = AdClassifier(config=test_config, db_session=db.session)
        feed = Feed(
            title="Example Show",
            description="<p>A show about <b>examples</b>.</p>",
            rss_url="https://example.com/feed.xml",
            ad_detection_hint="Hosts read Patreon credits at the end.",
        )
        db.session.add(feed)
        db.session.commit()

        earlier = []
        for index in range(2):
            post = Post(
                feed_id=feed.id,
                guid=f"earlier-{index}",
                title=f"Earlier {index}",
                download_url=f"https://example.com/{index}.mp3",
                processed_audio_path=f"/srv/{index}.mp3",
                release_date=datetime(2026, 1, index + 1, tzinfo=UTC),
            )
            db.session.add(post)
            earlier.append(post)
        current = Post(
            feed_id=feed.id,
            guid="current",
            title="Current Episode",
            download_url="https://example.com/current.mp3",
            release_date=datetime(2026, 2, 1, tzinfo=UTC),
        )
        db.session.add(current)
        db.session.commit()

        for post in earlier:
            call = ModelCall(
                post_id=post.id,
                model_name="m",
                prompt="p",
                first_segment_sequence_num=0,
                last_segment_sequence_num=0,
                status="success",
            )
            segment = TranscriptSegment(
                post_id=post.id,
                sequence_num=0,
                start_time=0.0,
                end_time=5.0,
                text="Try Squarespace today at squarespace.com/example.",
            )
            db.session.add_all([call, segment])
            db.session.commit()
            db.session.add(
                Identification(
                    transcript_segment_id=segment.id,
                    model_call_id=call.id,
                    confidence=0.95,
                    label="ad",
                )
            )
        db.session.commit()

        user_prompt = classifier._generate_user_prompt(
            current_chunk_db_segments=[],
            all_transcript_segments=[],
            post=current,
            user_prompt_template=Template(
                "{{ feed_title }}|{{ feed_description }}|{{ episode_title }}|"
                "{{ known_sponsors }}|{{ feed_hint }}"
            ),
            includes_start=False,
            includes_end=False,
        )

    assert user_prompt == (
        "Example Show|A show about examples .|Current Episode|"
        "Squarespace|Hosts read Patreon credits at the end."
    )


def _model_call() -> ModelCall:
    return ModelCall(
        id=7,
        post_id=1,
        model_name="test-model",
        prompt="prompt",
        first_segment_sequence_num=0,
        last_segment_sequence_num=2,
    )


def test_create_identifications_records_kept_promos(
    test_classifier_with_mocks: AdClassifier,
) -> None:
    classifier = test_classifier_with_mocks
    classifier.config.self_promo_action = "keep"
    classifier.config.output.min_confidence = 0.74
    classifier.db_session.get.return_value = SimpleNamespace(feed=None)
    prediction_list = AdSegmentPredictionList(
        ad_segments=[
            AdSegmentPrediction(
                segment_offset=20.0, confidence=0.9, category="self_promo"
            ),
            AdSegmentPrediction(
                segment_offset=60.0, confidence=0.5, category="self_promo"
            ),
        ]
    )
    with (
        patch.object(
            classifier, "_insert_identifications_batched", return_value=1
        ) as insert,
        patch.object(classifier, "_segment_has_ad_identification", return_value=False),
    ):
        classifier._create_identifications(
            prediction_list=prediction_list,
            current_chunk_db_segments=_promo_test_segments(),
            model_call=_model_call(),
        )
    assert insert.call_args.args[0] == [
        {
            "transcript_segment_id": 3,
            "model_call_id": 7,
            "label": "kept_promo",
            "confidence": 0.9,
        }
    ]


def test_preroll_look_back_skips_kept_promo(
    test_classifier_with_mocks: AdClassifier,
) -> None:
    classifier = test_classifier_with_mocks
    classifier.config.self_promo_action = "keep"
    classifier.db_session.get.return_value = SimpleNamespace(feed=None)
    # The sponsor read is listed first; the plug before it is still protected.
    prediction_list = AdSegmentPredictionList(
        ad_segments=[
            AdSegmentPrediction(
                segment_offset=20.0, confidence=0.95, category="sponsor"
            ),
            AdSegmentPrediction(
                segment_offset=0.0, confidence=0.9, category="self_promo"
            ),
        ]
    )
    with (
        patch.object(
            classifier, "_insert_identifications_batched", return_value=1
        ) as insert,
        patch.object(classifier, "_segment_has_ad_identification", return_value=False),
        patch.object(classifier, "_kept_promo_segment_ids", return_value=set()),
    ):
        classifier._create_identifications(
            prediction_list=prediction_list,
            current_chunk_db_segments=_promo_test_segments(),
            model_call=_model_call(),
        )
    rows = {(r["transcript_segment_id"], r["label"]) for r in insert.call_args.args[0]}
    assert rows == {(1, "kept_promo"), (3, "ad"), (2, "ad")}


def test_expand_neighbors_skips_kept_promo(
    test_classifier_with_mocks: AdClassifier,
) -> None:
    classifier = test_classifier_with_mocks
    classifier.config.enable_boundary_refinement = True
    segments = {
        seq: TranscriptSegment(
            id=seq + 1,
            post_id=1,
            sequence_num=seq,
            start_time=float(seq * 6),
            end_time=float(seq * 6 + 6),
            text="Join us at patreon.com/thisshow" if seq == 3 else "Talk",
        )
        for seq in range(5)
    }
    ad = Identification(
        transcript_segment_id=3, model_call_id=7, label="ad", confidence=0.9
    )
    ad.transcript_segment = segments[2]
    with (
        patch.object(classifier, "_get_segments_bulk", return_value=segments),
        patch.object(classifier, "_get_existing_ids_bulk", return_value=set()),
        patch.object(classifier, "_kept_promo_segment_ids", return_value={4}),
        patch.object(
            classifier, "_create_identifications_bulk", return_value=0
        ) as create,
    ):
        classifier.expand_neighbors_bulk(
            ad_identifications=[ad], model_call=_model_call(), post_id=1, window=2
        )
    created = {row["transcript_segment_id"] for row in create.call_args.args[0]}
    # Line 3 has a strong cue 6 s from the ad but is a kept promo; lines 0
    # and 4 are too far without a cue.
    assert created == {2}


def test_apply_refinement_skips_touching_and_kept_lines(
    test_classifier_with_mocks: AdClassifier,
) -> None:
    classifier = test_classifier_with_mocks
    segments = [
        TranscriptSegment(
            id=i + 1,
            post_id=1,
            sequence_num=i,
            start_time=float(i * 10),
            end_time=float(i * 10 + 10),
            text=f"Line {i}",
        )
        for i in range(5)
    ]
    block = {"identifications": [], "confidence": 0.9}
    refinement = SimpleNamespace(refined_start=10.0, refined_end=40.0)
    with (
        patch.object(classifier, "_kept_promo_segment_ids", return_value={3}),
        patch.object(classifier, "_replace_identifications_batched") as replace,
    ):
        classifier._apply_refinement(
            block,
            refinement,
            segments,
            Post(id=1),
            _model_call(),
        )
    new_rows = replace.call_args.kwargs["new_identifications"]
    # Lines 0 (ends at 10) and 4 (starts at 40) only touch the window; line 2
    # is a kept promo.
    assert [row["transcript_segment_id"] for row in new_rows] == [2, 4]


def test_kept_promo_segment_ids_excludes_lines_marked_as_ads(
    test_config: Config, app: Flask
) -> None:
    with app.app_context():
        classifier = AdClassifier(config=test_config, db_session=db.session)
        feed = Feed(title="Test Feed", rss_url="https://example.com/feed.xml")
        db.session.add(feed)
        db.session.commit()
        post = Post(
            feed_id=feed.id,
            guid="kept-ids-guid",
            title="Kept Ids Episode",
            download_url="https://example.com/audio.mp3",
        )
        db.session.add(post)
        db.session.commit()
        call = ModelCall(
            post_id=post.id,
            first_segment_sequence_num=0,
            last_segment_sequence_num=2,
            model_name="test-model",
            prompt="Classify ads",
            status="success",
        )
        db.session.add(call)
        db.session.commit()
        segments = [
            TranscriptSegment(
                post_id=post.id,
                sequence_num=i,
                start_time=float(i * 6),
                end_time=float(i * 6 + 6),
                text=f"Line {i}",
            )
            for i in range(3)
        ]
        db.session.add_all(segments)
        db.session.commit()
        db.session.add_all(
            [
                Identification(
                    transcript_segment_id=segments[0].id,
                    model_call_id=call.id,
                    label="kept_promo",
                    confidence=0.9,
                ),
                Identification(
                    transcript_segment_id=segments[1].id,
                    model_call_id=call.id,
                    label="kept_promo",
                    confidence=0.9,
                ),
                Identification(
                    transcript_segment_id=segments[1].id,
                    model_call_id=call.id,
                    label="ad",
                    confidence=0.9,
                ),
            ]
        )
        db.session.commit()

        assert classifier._kept_promo_segment_ids(post.id) == {segments[0].id}
