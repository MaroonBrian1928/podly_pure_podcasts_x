import logging
from typing import Any
from unittest.mock import patch

import httpx
import litellm
import pytest
from pydantic import BaseModel

from podcast_processor.llm_model_call_utils import (
    compute_estimated_cost_usd,
    extract_litellm_usage,
)
from shared.llm_completion import INTERACTIONS_URL, llm_completion


@pytest.fixture(autouse=True)
def enable_interactions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_GEMINI_API", "interactions")


class _Schema(BaseModel):
    answer: str


def _interaction(text: str = "hi", status: str = "completed") -> dict[str, Any]:
    return {
        "id": "v1_abc",
        "status": status,
        "steps": [
            {"type": "thought", "signature": "x"},
            {"type": "model_output", "content": [{"type": "text", "text": text}]},
        ],
        "usage": {
            "total_input_tokens": 10,
            "total_output_tokens": 4,
            "total_thought_tokens": 2,
            "total_tokens": 16,
        },
    }


def _response(status: int, body: Any) -> httpx.Response:
    return httpx.Response(
        status, json=body, request=httpx.Request("POST", INTERACTIONS_URL)
    )


def test_non_gemini_models_use_litellm() -> None:
    with patch("litellm.completion", return_value="sentinel") as completion:
        result = llm_completion(
            model="openai/gpt-5-mini",
            messages=[],
            temperature=0.1,
            gemini_api="interactions",
        )
    assert result == "sentinel"
    completion.assert_called_once_with(
        model="openai/gpt-5-mini", messages=[], temperature=0.1
    )


@pytest.mark.parametrize("env_value", [None, "litellm", "invalid"])
def test_gemini_uses_litellm_by_default(
    monkeypatch: pytest.MonkeyPatch, env_value: str | None
) -> None:
    if env_value is None:
        monkeypatch.delenv("LLM_GEMINI_API", raising=False)
    else:
        monkeypatch.setenv("LLM_GEMINI_API", env_value)
    with patch("litellm.completion", return_value="sentinel") as completion:
        assert (
            llm_completion(model="gemini/gemini-3-flash-preview", messages=[])
            == "sentinel"
        )
    completion.assert_called_once_with(
        model="gemini/gemini-3-flash-preview", messages=[]
    )


def test_gemini_explicit_mode_and_env_precedence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LLM_GEMINI_API", raising=False)
    with patch("httpx.post", return_value=_response(200, _interaction())) as post:
        result = llm_completion(
            model="gemini/gemini-3-flash-preview",
            messages=[],
            gemini_api="interactions",
        )
    assert post.call_count == 1
    assert result.choices[0].message.content == "hi"

    # Explicit LLM_GEMINI_API=litellm env var overrides configured mode.
    monkeypatch.setenv("LLM_GEMINI_API", "litellm")
    with patch("litellm.completion", return_value="sentinel") as completion:
        assert (
            llm_completion(
                model="gemini/gemini-3-flash-preview",
                messages=[],
                gemini_api="interactions",
            )
            == "sentinel"
        )
    completion.assert_called_once_with(
        model="gemini/gemini-3-flash-preview", messages=[]
    )


def test_gemini_preserves_reasoning_tier_cache_usage_and_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "env-key")
    interaction = _interaction()
    interaction["usage"]["total_cached_tokens"] = 3
    interaction["usage"]["total_tool_use_tokens"] = 2
    interaction["service_tier"] = "standard"
    with patch("httpx.post", return_value=_response(200, interaction)) as post:
        result = llm_completion(
            model="gemini/gemini-3-flash-preview",
            messages=[],
            reasoning_effort="LOW",
            service_tier="flex",
            api_key="configured-key",
        )
    assert post.call_args.kwargs["headers"]["x-goog-api-key"] == "configured-key"
    body = post.call_args.kwargs["json"]
    assert body["generation_config"]["thinking_level"] == "low"
    assert body["service_tier"] == "flex"
    assert result.usage.prompt_tokens_details.cached_tokens == 3
    assert result.usage.prompt_tokens == 12
    assert result.service_tier == "standard"

    usage = extract_litellm_usage(result)
    assert usage == {
        "prompt_tokens": 12,
        "cached_prompt_tokens": 3,
        "completion_tokens": 6,
        "total_tokens": 16,
    }
    monkeypatch.setitem(
        litellm.model_cost,
        "gemini/gemini-3-flash-preview",
        {
            "input_cost_per_token": 0.001,
            "cache_read_input_token_cost": 0.0001,
            "output_cost_per_token": 0.002,
        },
    )
    cost = compute_estimated_cost_usd(
        model_name="gemini/gemini-3-flash-preview",
        service_tier=None,
        prompt=None,
        usage=usage,
        logger=logging.getLogger("test"),
        log_prefix="test",
    )
    # 9 uncached * 0.001 + 3 cached * 0.0001 + 6 output * 0.002 = 0.0213
    assert cost == pytest.approx(0.0213)


def test_gemini_omits_unsupported_tier_and_reasoning_values() -> None:
    with patch("httpx.post", return_value=_response(200, _interaction())) as post:
        llm_completion(
            model="gemini/gemini-3-flash-preview",
            messages=[],
            reasoning_effort="ultra",
            service_tier="auto",
        )
    body = post.call_args.kwargs["json"]
    assert "service_tier" not in body
    assert "generation_config" not in body


def test_gemini_api_key_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-env-key")
    monkeypatch.setenv("LLM_API_KEY", "llm-env-key")
    monkeypatch.setattr(litellm, "api_key", "litellm-key")

    with patch("httpx.post", return_value=_response(200, _interaction())) as post:
        llm_completion(
            model="gemini/gemini-3-flash-preview", messages=[], api_key="explicit-key"
        )
    assert post.call_args.kwargs["headers"]["x-goog-api-key"] == "explicit-key"

    with patch("httpx.post", return_value=_response(200, _interaction())) as post:
        llm_completion(model="gemini/gemini-3-flash-preview", messages=[])
    assert post.call_args.kwargs["headers"]["x-goog-api-key"] == "gemini-env-key"

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with patch("httpx.post", return_value=_response(200, _interaction())) as post:
        llm_completion(model="gemini/gemini-3-flash-preview", messages=[])
    assert post.call_args.kwargs["headers"]["x-goog-api-key"] == "llm-env-key"

    monkeypatch.delenv("LLM_API_KEY", raising=False)
    with patch("httpx.post", return_value=_response(200, _interaction())) as post:
        llm_completion(model="gemini/gemini-3-flash-preview", messages=[])
    assert post.call_args.kwargs["headers"]["x-goog-api-key"] == "litellm-key"


def test_gemini_errors_do_not_expose_api_key() -> None:
    response = _response(400, {"error": {"message": "Invalid key secret-key"}})
    with patch("httpx.post", return_value=response):
        with pytest.raises(litellm.BadRequestError) as error:
            llm_completion(
                model="gemini/gemini-3-flash-preview",
                messages=[],
                api_key="secret-key",
            )
    assert "secret-key" not in str(error.value)
    assert "[redacted]" in str(error.value)

    with patch("httpx.post", side_effect=httpx.ReadTimeout("timeout with secret-key")):
        with pytest.raises(litellm.Timeout) as timeout_err:
            llm_completion(
                model="gemini/gemini-3-flash-preview",
                messages=[],
                api_key="secret-key",
            )
    assert "secret-key" not in str(timeout_err.value)

    with patch(
        "httpx.post", side_effect=httpx.ConnectError("connect error secret-key")
    ):
        with pytest.raises(litellm.APIConnectionError) as conn_err:
            llm_completion(
                model="gemini/gemini-3-flash-preview",
                messages=[],
                api_key="secret-key",
            )
    assert "secret-key" not in str(conn_err.value)


def test_gemini_request_shape_and_response_mapping() -> None:
    with patch("httpx.post", return_value=_response(200, _interaction())) as post:
        result = llm_completion(
            model="gemini/gemini-3-flash-preview",
            messages=[
                {"role": "system", "content": "Be terse."},
                {"role": "developer", "content": "Return JSON."},
                {"role": "user", "content": "Hello"},
                {"role": "assistant", "content": "Hi"},
                {"role": "user", "content": [{"type": "text", "text": "Again"}]},
            ],
            temperature=0.1,
            top_p=0.9,
            max_tokens=300,
            timeout=30,
            api_key="k",
            response_format=_Schema,
        )

    url = post.call_args.args[0]
    body = post.call_args.kwargs["json"]
    assert url == INTERACTIONS_URL
    assert post.call_args.kwargs["headers"] == {"x-goog-api-key": "k"}
    assert post.call_args.kwargs["timeout"] == 30.0
    assert body["model"] == "gemini-3-flash-preview"
    assert body["store"] is False
    assert body["system_instruction"] == "Be terse.\n\nReturn JSON."
    assert [s["type"] for s in body["input"]] == [
        "user_input",
        "model_output",
        "user_input",
    ]
    assert body["input"][2]["content"] == [{"type": "text", "text": "Again"}]
    assert body["generation_config"] == {"max_output_tokens": 300}
    assert body["response_format"]["schema"]["properties"]["answer"]["type"] == "string"
    assert "temperature" not in str(body) and "top_p" not in str(body)

    assert result.choices[0].message.content == "hi"
    assert result.choices[0].finish_reason == "stop"
    assert result.usage.prompt_tokens == 10
    assert result.usage.completion_tokens == 6
    assert result.usage.total_tokens == 16


def test_gemini_json_object_and_json_schema_response_formats() -> None:
    with patch("httpx.post", return_value=_response(200, _interaction())) as post:
        llm_completion(
            model="gemini/gemini-3-flash-preview",
            messages=[{"role": "user", "content": "x"}],
            max_completion_tokens=50,
            response_format={"type": "json_object"},
        )
    body = post.call_args.kwargs["json"]
    assert body["response_format"] == {"type": "text", "mime_type": "application/json"}
    assert "response_mime_type" not in body
    assert body["generation_config"] == {"max_output_tokens": 50}

    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
    with patch("httpx.post", return_value=_response(200, _interaction())) as post:
        llm_completion(
            model="gemini/gemini-3-flash-preview",
            messages=[{"role": "user", "content": "x"}],
            response_format={"type": "json_schema", "json_schema": {"schema": schema}},
        )
    assert post.call_args.kwargs["json"]["response_format"] == {
        "type": "text",
        "mime_type": "application/json",
        "schema": schema,
    }


def test_gemini_incomplete_maps_to_length() -> None:
    with patch(
        "httpx.post", return_value=_response(200, _interaction("", "incomplete"))
    ):
        result = llm_completion(model="gemini/gemini-3-flash-preview", messages=[])
    assert result.choices[0].finish_reason == "length"
    assert result.choices[0].message.content is None


@pytest.mark.parametrize(
    "status,body,exc",
    [
        (
            401,
            {"error": {"message": "unauthenticated", "code": "unauthenticated"}},
            litellm.AuthenticationError,
        ),
        (
            403,
            {"error": {"message": "forbidden", "code": "permission_denied"}},
            litellm.AuthenticationError,
        ),
        (
            429,
            {"error": {"message": "quota", "code": "resource_exhausted"}},
            litellm.RateLimitError,
        ),
        (
            500,
            {"error": {"message": "boom", "code": "internal"}},
            litellm.InternalServerError,
        ),
        (
            503,
            {"error": {"message": "busy", "code": "unavailable"}},
            litellm.ServiceUnavailableError,
        ),
        (
            404,
            {"error": {"message": "no model", "code": "not_found"}},
            litellm.NotFoundError,
        ),
        (
            400,
            [
                {
                    "error": {
                        "code": 400,
                        "message": "API key not valid",
                        "status": "INVALID_ARGUMENT",
                    }
                }
            ],
            litellm.BadRequestError,
        ),
    ],
)
def test_gemini_errors_raise_litellm_types(
    status: int, body: Any, exc: type[Exception]
) -> None:
    with patch("httpx.post", return_value=_response(status, body)):
        with pytest.raises(exc) as info:
            llm_completion(model="gemini/gemini-3-flash-preview", messages=[])
    assert str(status) in str(info.value)


def test_gemini_timeout_and_connection_errors() -> None:
    with patch("httpx.post", side_effect=httpx.ReadTimeout("slow")):
        with pytest.raises(litellm.Timeout):
            llm_completion(model="gemini/gemini-3-flash-preview", messages=[])

    with patch("httpx.post", side_effect=httpx.ConnectError("refused")):
        with pytest.raises(litellm.APIConnectionError):
            llm_completion(model="gemini/gemini-3-flash-preview", messages=[])
