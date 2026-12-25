from __future__ import annotations

from typing import Final

# Centralized default values for application configuration.
# Single source of truth for defaults across runtime, DB models, and Pydantic config.

# LLM defaults
LLM_DEFAULT_MODEL = "groq/openai/gpt-oss-120b"
OPENAI_DEFAULT_MAX_TOKENS = 4096
OPENAI_DEFAULT_TIMEOUT_SEC = 300
LLM_DEFAULT_MAX_CONCURRENT_CALLS = 3
LLM_DEFAULT_MAX_RETRY_ATTEMPTS = 5
LLM_ENABLE_TOKEN_RATE_LIMITING = False
LLM_MAX_INPUT_TOKENS_PER_CALL: int | None = None
LLM_MAX_INPUT_TOKENS_PER_MINUTE: int | None = None
ENABLE_BOUNDARY_REFINEMENT = True
ENABLE_WORD_LEVEL_BOUNDARY_REFINDER = False
ENABLE_LLM_CHAPTER_FALLBACK_TAGGING = False
# Send the FULL transcript text of each topic block to the chapter LLM instead
# of the truncated head+middle sample. ~2-3x the prompt tokens of the default,
# but the model sees every topic transition. Per-feed override available.
CHAPTER_FULL_BLOCK_TEXT = False
SELF_PROMO_ACTION: Final = "keep"
CROSS_PROMO_ACTION: Final = "cut"
# litellm `service_tier` kwarg forwarded to providers that support it
# (currently OpenAI and Google Gemini). "flex" trades latency for ~50% lower
# cost and surfaces 429/503 under load; "priority" trades cost for speed;
# "auto" lets the provider choose; "default" leaves the kwarg unset.
# When set to "flex", the call wrapper retries with exponential backoff and
# falls back to the standard tier on the final attempt if the tier is
# exhausted. Non-supported providers (Anthropic, Groq, xAI, ...) are skipped.
LLM_SERVICE_TIER = "default"
LLM_SERVICE_TIER_MAX_RETRIES = 3
LLM_SERVICE_TIER_BASE_DELAY_SEC = 5
# Classifier chunking / output format defaults
# (null max chunk seconds = segment-count chunking; 'offsets' = default prompt/parser).
CLASSIFIER_MAX_CHUNK_SECONDS: int | None = None
CLASSIFIER_CHUNK_OVERLAP_SECONDS = 0
CLASSIFIER_OUTPUT_FORMAT = "offsets"

# Whisper defaults
WHISPER_DEFAULT_TYPE = "groq"
WHISPER_REMOTE_BASE_URL = "https://api.openai.com/v1"
WHISPER_REMOTE_MODEL = "whisper-1"
WHISPER_REMOTE_LANGUAGE = "en"
WHISPER_REMOTE_TIMEOUT_SEC = 600
WHISPER_REMOTE_CHUNKSIZE_MB = 24
WHISPER_REMOTE_DIARIZE = False
WHISPER_REMOTE_SPEAKER_EMBEDDINGS = False

WHISPER_GROQ_MODEL = "whisper-large-v3-turbo"
WHISPER_GROQ_LANGUAGE = "en"
WHISPER_GROQ_MAX_RETRIES = 0

# Processing defaults
PROCESSING_NUM_SEGMENTS_TO_INPUT_TO_PROMPT = 60
PROCESSING_MAX_OVERLAP_SEGMENTS = 30
# Ask the transcription service for per-word timestamps and keep them on the
# post. The word-level boundary refiner and profanity bleeping need them and
# request them regardless of this setting.
PROCESSING_RECORD_WORD_TIMESTAMPS = True

# Output defaults
OUTPUT_FADE_MS = 3000
OUTPUT_BLEEP_PADDING_START_MS = 150
OUTPUT_BLEEP_PADDING_END_MS = 150
OUTPUT_MIN_AD_SEGMENT_SEPARATION_SECONDS = 60
OUTPUT_MIN_AD_SEGMENT_LENGTH_SECONDS = 14
OUTPUT_MIN_CONFIDENCE = 0.8
# When True, an LLM-strategy run that finishes with zero ad windows *and*
# encountered at least one classification-response parse error is
# auto-requeued exactly once. Off by default so the behavior change is opt-in.
OUTPUT_AUTO_RETRY_ZERO_ADS_ON_PARSE_ERROR = False

# App defaults
APP_BACKGROUND_UPDATE_INTERVAL_MINUTE = 30
APP_AUTOMATICALLY_WHITELIST_NEW_EPISODES = True
APP_NUM_EPISODES_TO_WHITELIST_FROM_ARCHIVE_OF_NEW_FEED = 1
APP_POST_CLEANUP_RETENTION_DAYS = 5
APP_ENABLE_PUBLIC_LANDING_PAGE = False
APP_USER_LIMIT_TOTAL: int | None = None
APP_AUTOPROCESS_ON_DOWNLOAD = False
APP_COST_RATE_PER_HOUR = 0.04
APP_WHISPER_COST_RATE_PER_HOUR = APP_COST_RATE_PER_HOUR
APP_INA_COST_RATE_PER_HOUR = 0.0

# Notification (Apprise) defaults
NOTIFY_ENABLED = False
NOTIFY_APPRISE_URLS: list[str] = []
NOTIFY_INCLUDE_LLM_EXPLANATION = True
# Per-event toggles (the UI renders these as a checklist).
NOTIFY_ON_FAILURE = True
NOTIFY_ON_SUCCESS = False
NOTIFY_ON_RUST_FALLBACK = False

# Credits defaults
MINUTES_PER_CREDIT = 60

# Chapter filter defaults
AD_DETECTION_DEFAULT_STRATEGY = "llm"
CHAPTER_FILTER_DEFAULT_STRINGS = (
    "sponsor,advertisement,ad break,promo,brought to you by"
)
