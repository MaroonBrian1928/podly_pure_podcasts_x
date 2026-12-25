"""Shared helpers for working with LLM provider quirks."""

from __future__ import annotations

import logging
import re
from typing import Any, Final

logger = logging.getLogger("global_logger")

# Patterns for models that require the `max_completion_tokens` parameter
# instead of the legacy `max_tokens`. OpenAI began enforcing this on the
# newer gpt-4o / gpt-5+ / o1 style models.
_GPT5_PLUS_MODEL = re.compile(r"gpt-([5-9]|\d{2,})")
_MAX_COMPLETION_TOKEN_MODELS: Final[tuple[str, ...]] = (
    "gpt-4o",
    "o1-",
    "o1_",
    "o1/",
    "chatgpt-4o-latest",
)


# Sampling parameters some models no longer accept at non-default values.
_SAMPLING_PARAMS: Final[tuple[str, ...]] = ("temperature", "top_p", "top_k")


def model_uses_max_completion_tokens(model_name: str | None) -> bool:
    """Return True when the target model expects `max_completion_tokens`."""
    if not model_name:
        return False
    model_lower = model_name.lower()
    return bool(_GPT5_PLUS_MODEL.search(model_lower)) or any(
        pattern in model_lower for pattern in _MAX_COMPLETION_TOKEN_MODELS
    )


def model_supports_structured_outputs(model_name: str | None) -> bool:
    """Check if a model supports structured outputs via litellm.

    Uses litellm's supports_response_schema() function to check if the model
    supports the response_format parameter with json_schema type.
    """
    if not model_name:
        return False
    try:
        from litellm import supports_response_schema

        return bool(supports_response_schema(model=model_name))
    except Exception:  # noqa: BLE001
        return False


def model_supports_sampling_params(model_name: str | None) -> bool:
    """Return False when LiteLLM's model map says the model rejects sampling params.

    Claude Opus 4.7+ and the Claude 5 models accept only the default
    temperature and no top_p/top_k. LiteLLM marks them with
    `supports_sampling_params: false` and raises UnsupportedParamsError for any
    other value. `litellm.get_model_info()` leaves that flag out, so read the
    raw model map. Models without the flag are assumed to accept the params.
    """
    if not model_name:
        return True

    import litellm

    model_cost = getattr(litellm, "model_cost", None) or {}
    # Route prefixes can stack ("bedrock/converse/global.anthropic.claude-opus-4-7"
    # is keyed as "global.anthropic.claude-opus-4-7"), so try the full name and
    # then each suffix after a "/", longest first.
    parts = model_name.split("/")
    candidates = ["/".join(parts[index:]) for index in range(len(parts))]
    for candidate in candidates:
        entry = model_cost.get(candidate)
        if isinstance(entry, dict):
            flag = entry.get("supports_sampling_params")
            if isinstance(flag, bool):
                return flag
    return True


def normalize_completion_args_for_model(
    completion_args: dict[str, Any],
) -> dict[str, Any]:
    """Apply provider limits/quirks from LiteLLM metadata in place."""
    model_name = str(completion_args.get("model") or "")
    if not model_name:
        return completion_args

    # Current OpenAI reasoning models reject non-default temperature values.
    if model_uses_max_completion_tokens(model_name):
        completion_args.pop("temperature", None)

    # Models without sampling params use the provider default instead.
    if not model_supports_sampling_params(model_name):
        for key in _SAMPLING_PARAMS:
            completion_args.pop(key, None)

    try:
        import litellm

        model_info = litellm.get_model_info(model_name)
    except Exception as exc:  # noqa: BLE001
        # GPT reasoning models reject oversized output limits. If metadata is
        # unavailable, use the provider default instead of forwarding a value
        # that may be invalid for the selected model.
        if model_uses_max_completion_tokens(model_name):
            completion_args.pop("max_completion_tokens", None)
            completion_args.pop("max_tokens", None)
        logger.warning(
            "Unable to load LiteLLM metadata for %s; omitted explicit output "
            "limit for reasoning model: %s",
            model_name,
            exc,
        )
        return completion_args

    max_output_tokens = model_info.get("max_output_tokens") or model_info.get(
        "max_tokens"
    )
    if max_output_tokens is None:
        return completion_args
    try:
        output_limit = int(max_output_tokens)
    except TypeError, ValueError:
        return completion_args
    if output_limit <= 0:
        return completion_args

    for key in ("max_completion_tokens", "max_tokens"):
        configured_value = completion_args.get(key)
        if configured_value is None:
            continue
        try:
            completion_args[key] = min(int(configured_value), output_limit)
        except TypeError, ValueError:
            continue
    return completion_args
