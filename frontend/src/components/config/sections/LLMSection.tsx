import { toast } from 'react-hot-toast';
import { configApi } from '../../../services/api';
import { useConfigContext } from '../ConfigContext';
import { getClassifierChunkValidationErrors } from '../../../hooks/useConfigState';
import { Section, Field, ToggleField, SaveButton, TestButton } from '../shared';
import type { LLMConfig, PromoAction } from '../../../types';

const LLM_MODEL_ALIASES: string[] = [
  'openai/gpt-4',
  'openai/gpt-4o',
  'anthropic/claude-3.5-sonnet',
  'anthropic/claude-3.5-haiku',
  'gemini/gemini-3-flash-preview',
  'gemini/gemini-2.0-flash',
  'gemini/gemini-1.5-pro',
  'gemini/gemini-1.5-flash',
  'groq/openai/gpt-oss-120b',
];

const numberOrNull = (value: string) => (value === '' ? null : Number(value));

export default function LLMSection() {
  const { pending, setField, updatePending, getEnvHint, isFieldReadOnly, handleSave, isSaving } =
    useConfigContext();

  if (!pending) return null;

  const apiKeyReadOnly = isFieldReadOnly('llm.llm_api_key');
  const baseUrlReadOnly = isFieldReadOnly('llm.openai_base_url');
  const modelReadOnly = isFieldReadOnly('llm.llm_model');
  const timeoutReadOnly = isFieldReadOnly('llm.openai_timeout');
  const maxTokensReadOnly = isFieldReadOnly('llm.openai_max_tokens');
  const maxConcurrentReadOnly = isFieldReadOnly('llm.llm_max_concurrent_calls');
  const maxRetriesReadOnly = isFieldReadOnly('llm.llm_max_retry_attempts');
  const tokenRateLimitReadOnly = isFieldReadOnly('llm.llm_enable_token_rate_limiting');
  const maxInputPerCallReadOnly = isFieldReadOnly('llm.llm_max_input_tokens_per_call');
  const maxInputPerMinReadOnly = isFieldReadOnly('llm.llm_max_input_tokens_per_minute');
  const serviceTierReadOnly = isFieldReadOnly('llm.llm_service_tier');
  const classifierOutputFormatReadOnly = isFieldReadOnly('llm.classifier_output_format');
  const classifierMaxChunkReadOnly = isFieldReadOnly('llm.classifier_max_chunk_seconds');
  const classifierChunkOverlapReadOnly = isFieldReadOnly('llm.classifier_chunk_overlap_seconds');
  const { maxChunkError, overlapError, firstError: classifierValidationError } =
    getClassifierChunkValidationErrors(pending.llm);
  const maxChunkSeconds = pending.llm?.classifier_max_chunk_seconds ?? null;

  const isWholeEpisodePresetActive =
    pending.llm?.classifier_max_chunk_seconds === 7200 &&
    (pending.llm?.classifier_chunk_overlap_seconds ?? 0) === 900 &&
    (pending.llm?.classifier_output_format ?? 'offsets') === 'spans';

  const isChunkedDefaultActive =
    (pending.llm?.classifier_max_chunk_seconds ?? null) === null &&
    (pending.llm?.classifier_chunk_overlap_seconds ?? 0) === 0 &&
    (pending.llm?.classifier_output_format ?? 'offsets') === 'offsets';

  const applyWholeEpisodePreset = () => {
    updatePending((prev) => ({
      ...prev,
      llm: {
        ...prev.llm,
        ...(!classifierMaxChunkReadOnly ? { classifier_max_chunk_seconds: 7200 } : {}),
        ...(!classifierChunkOverlapReadOnly ? { classifier_chunk_overlap_seconds: 900 } : {}),
        ...(!classifierOutputFormatReadOnly ? { classifier_output_format: 'spans' } : {}),
      },
    }));
  };

  const applyChunkedDefaultPreset = () => {
    updatePending((prev) => ({
      ...prev,
      llm: {
        ...prev.llm,
        ...(!classifierMaxChunkReadOnly ? { classifier_max_chunk_seconds: null } : {}),
        ...(!classifierChunkOverlapReadOnly ? { classifier_chunk_overlap_seconds: 0 } : {}),
        ...(!classifierOutputFormatReadOnly ? { classifier_output_format: 'offsets' } : {}),
      },
    }));
  };

  const handleTestLLM = () => {
    toast.promise(configApi.testLLM({ llm: pending.llm as LLMConfig }), {
      loading: 'Testing connection…',
      success: (res: { ok: boolean; message?: string }) => res?.message || 'LLM connection OK',
      error: (err: unknown) => {
        const e = err as {
          response?: { data?: { error?: string; message?: string } };
          message?: string;
        };
        return (
          e?.response?.data?.error ||
          e?.response?.data?.message ||
          e?.message ||
          'LLM connection failed'
        );
      },
    });
  };

  return (
    <div className="space-y-6">
      <Section title="Connection">
        <Field label="Model" envMeta={getEnvHint('llm.llm_model')}>
          <input
            list="llm-model-datalist"
            className="input"
            type="text"
            value={pending?.llm?.llm_model ?? ''}
            onChange={(e) => setField(['llm', 'llm_model'], e.target.value)}
            placeholder="e.g. groq/openai/gpt-oss-120b"
            disabled={modelReadOnly}
          />
        </Field>
        <Field label="API key" envMeta={getEnvHint('llm.llm_api_key')}>
          <input
            className="input"
            type="text"
            placeholder={pending?.llm?.llm_api_key_preview || ''}
            value={pending?.llm?.llm_api_key || ''}
            onChange={(e) => setField(['llm', 'llm_api_key'], e.target.value)}
            disabled={apiKeyReadOnly}
          />
        </Field>
        <Field
          label="Base URL"
          envMeta={getEnvHint('llm.openai_base_url')}
          hint="Only used for models without a provider prefix, such as gpt-4o, or a self-hosted OpenAI-compatible server. Leave blank for Groq, Anthropic and Gemini models."
        >
          <input
            className="input"
            type="text"
            placeholder="https://api.openai.com/v1"
            value={pending?.llm?.openai_base_url || ''}
            onChange={(e) => setField(['llm', 'openai_base_url'], e.target.value)}
            disabled={baseUrlReadOnly}
          />
        </Field>
        <TestButton onClick={handleTestLLM} label="Test connection" />
      </Section>

      <Section title="Ad detection">
        <div className="space-y-5">
          <div className="rounded-lg border border-gray-200 bg-gray-50/70 p-3.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <p className="text-sm font-medium text-gray-800">Classifier preset</p>
                <p className="text-xs text-gray-600">
                  Switch between default segment-chunked classification and whole-episode (one-shot)
                  spans mode without changing your LLM model.
                </p>
              </div>
              <div className="flex flex-wrap gap-2">
                <button
                  type="button"
                  onClick={applyWholeEpisodePreset}
                  disabled={
                    classifierMaxChunkReadOnly &&
                    classifierChunkOverlapReadOnly &&
                    classifierOutputFormatReadOnly
                  }
                  className={`rounded-md border px-3 py-1.5 text-xs font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-50 ${
                    isWholeEpisodePresetActive
                      ? 'border-blue-600 bg-blue-600 text-white'
                      : 'border-gray-300 bg-white text-gray-800 hover:bg-gray-100'
                  }`}
                >
                  Whole-episode (one-shot) preset
                </button>
                <button
                  type="button"
                  onClick={applyChunkedDefaultPreset}
                  disabled={
                    classifierMaxChunkReadOnly &&
                    classifierChunkOverlapReadOnly &&
                    classifierOutputFormatReadOnly
                  }
                  className={`rounded-md border px-3 py-1.5 text-xs font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-50 ${
                    isChunkedDefaultActive
                      ? 'border-blue-600 bg-blue-600 text-white'
                      : 'border-gray-300 bg-white text-gray-800 hover:bg-gray-100'
                  }`}
                >
                  Chunked (default)
                </button>
              </div>
            </div>
          </div>

          <div className="grid gap-5 sm:grid-cols-2">
            <Field
              label="Output format"
              hint="'offsets' returns per-segment timestamps; 'spans' returns whole-episode start/end ad windows."
              envMeta={getEnvHint('llm.classifier_output_format')}
            >
              <select
                className="input"
                value={pending?.llm?.classifier_output_format ?? 'offsets'}
                onChange={(e) => setField(['llm', 'classifier_output_format'], e.target.value)}
                disabled={classifierOutputFormatReadOnly}
              >
                <option value="offsets">Offsets (default)</option>
                <option value="spans">Spans (whole-episode / one-shot)</option>
              </select>
            </Field>
            <Field
              label="Max chunk duration (seconds, optional)"
              hint="Leave blank for segment-count chunking. Set e.g. 7200 for 2-hour whole-episode chunks."
              envMeta={getEnvHint('llm.classifier_max_chunk_seconds')}
            >
              <input
                className={`input ${maxChunkError ? 'border-red-500 focus:border-red-500' : ''}`}
                type="number"
                min={1}
                placeholder="Segment-count chunking"
                value={pending?.llm?.classifier_max_chunk_seconds ?? ''}
                onChange={(e) =>
                  setField(
                    ['llm', 'classifier_max_chunk_seconds'],
                    numberOrNull(e.target.value)
                  )
                }
                aria-invalid={Boolean(maxChunkError)}
                disabled={classifierMaxChunkReadOnly}
              />
              {maxChunkError ? (
                <p className="mt-1 text-xs text-red-600">{maxChunkError}</p>
              ) : null}
            </Field>
            <Field
              label="Chunk overlap (seconds)"
              hint="Overlap between adjacent duration-based chunks (e.g. 900 for 15 minutes). Must be less than max chunk duration."
              envMeta={getEnvHint('llm.classifier_chunk_overlap_seconds')}
            >
              <input
                className={`input ${overlapError ? 'border-red-500 focus:border-red-500' : ''}`}
                type="number"
                min={0}
                max={
                  maxChunkSeconds !== null && maxChunkSeconds > 1
                    ? maxChunkSeconds - 1
                    : undefined
                }
                value={pending?.llm?.classifier_chunk_overlap_seconds ?? 0}
                onChange={(e) =>
                  setField(
                    ['llm', 'classifier_chunk_overlap_seconds'],
                    e.target.value === '' ? 0 : Number(e.target.value)
                  )
                }
                aria-invalid={Boolean(overlapError)}
                disabled={classifierChunkOverlapReadOnly}
              />
              {overlapError ? (
                <p className="mt-1 text-xs text-red-600">{overlapError}</p>
              ) : null}
            </Field>
          </div>

          <div className="space-y-4">
            <ToggleField
              label="Refine ad boundaries"
              hint="Uses extra LLM calls to tighten where each ad starts and ends."
              checked={pending?.llm?.enable_boundary_refinement ?? true}
              onChange={(checked) => setField(['llm', 'enable_boundary_refinement'], checked)}
            />
            <ToggleField
              label="Refine boundaries at word level"
              hint="Uses saved WhisperX word timestamps for exact ad cuts and chapter start times; falls back to estimated timing when word timestamps are unavailable."
              checked={!!pending?.llm?.enable_word_level_boundary_refinder}
              onChange={(checked) =>
                setField(['llm', 'enable_word_level_boundary_refinder'], checked)
              }
            />
            {(pending?.llm?.classifier_output_format ?? 'offsets') === 'spans' ? (
              <p className="text-xs text-amber-700">
                Spans output doesn't label promos, so the two promo settings below and each feed's
                promo settings and ad-detection note have no effect. Everything the model marks as an
                ad is cut.
              </p>
            ) : null}
            <Field
              label="Promos for other shows"
              hint="Trailers and promos for any other podcast, including a show's hosts' other shows. Can be overridden per podcast in feed settings."
            >
              <select
                className="input"
                value={pending?.llm?.cross_promo_action ?? 'cut'}
                onChange={(e) => setField(['llm', 'cross_promo_action'], e.target.value as PromoAction)}
              >
                <option value="cut">Cut</option>
                <option value="keep">Keep</option>
              </select>
            </Field>
            <Field
              label="A show's own promotion"
              hint="Patreon and membership plugs, merch, tour dates and end credits. Paid sponsor reads are always cut. Can be overridden per podcast in feed settings."
            >
              <select
                className="input"
                value={pending?.llm?.self_promo_action ?? 'keep'}
                onChange={(e) => setField(['llm', 'self_promo_action'], e.target.value as PromoAction)}
              >
                <option value="keep">Keep</option>
                <option value="cut">Cut</option>
              </select>
            </Field>
            <ToggleField
              label="Retry once when no ads are found after parse errors"
              hint="Re-queues the episode once if the model found zero ads and at least one of its replies was malformed JSON."
              checked={!!pending?.output?.auto_retry_zero_ads_on_parse_error}
              onChange={(checked) =>
                setField(['output', 'auto_retry_zero_ads_on_parse_error'], checked)
              }
            />
          </div>
        </div>
      </Section>

      <Section title="Chapters">
        <div className="space-y-4">
          <ToggleField
            label="Tag chapters with the LLM"
            hint="Keeps embedded chapters when present; otherwise builds chapters from the description or transcript."
            checked={!!pending?.llm?.enable_llm_chapter_fallback_tagging}
            onChange={(checked) => setField(['llm', 'enable_llm_chapter_fallback_tagging'], checked)}
          />
          <ToggleField
            label="Send full transcript text for chapters"
            hint="More accurate chapter boundaries, at roughly 2-3x the prompt tokens. Can be overridden per podcast in feed settings."
            checked={!!pending?.llm?.chapter_full_block_text}
            onChange={(checked) => setField(['llm', 'chapter_full_block_text'], checked)}
          />
        </div>
      </Section>

      <Section title="Limits and cost" collapsible>
        <Field
          label="Service tier"
          envMeta={getEnvHint('llm.llm_service_tier')}
          hint="Passed to providers that support it (OpenAI, Gemini) and ignored by others. Flex is cheaper but slower: on rate limits it backs off and retries, then falls back to the standard tier. Priority is faster and costs more."
        >
          <select
            className="input"
            value={pending?.llm?.llm_service_tier ?? 'default'}
            onChange={(e) => setField(['llm', 'llm_service_tier'], e.target.value)}
            disabled={serviceTierReadOnly}
          >
            <option value="default">Default</option>
            <option value="flex">Flex</option>
            <option value="priority">Priority</option>
            <option value="auto">Auto</option>
          </select>
        </Field>
        <div className="grid gap-5 sm:grid-cols-2">
          <Field label="Timeout (seconds)" envMeta={getEnvHint('llm.openai_timeout')}>
            <input
              className="input"
              type="number"
              value={pending?.llm?.openai_timeout ?? 300}
              onChange={(e) => setField(['llm', 'openai_timeout'], Number(e.target.value))}
              disabled={timeoutReadOnly}
            />
          </Field>
          <Field label="Max output tokens" envMeta={getEnvHint('llm.openai_max_tokens')}>
            <input
              className="input"
              type="number"
              value={pending?.llm?.openai_max_tokens ?? 4096}
              onChange={(e) => setField(['llm', 'openai_max_tokens'], Number(e.target.value))}
              disabled={maxTokensReadOnly}
            />
          </Field>
          <Field label="Max concurrent calls" envMeta={getEnvHint('llm.llm_max_concurrent_calls')}>
            <input
              className="input"
              type="number"
              value={pending?.llm?.llm_max_concurrent_calls ?? 3}
              onChange={(e) => setField(['llm', 'llm_max_concurrent_calls'], Number(e.target.value))}
              disabled={maxConcurrentReadOnly}
            />
          </Field>
          <Field label="Max retry attempts" envMeta={getEnvHint('llm.llm_max_retry_attempts')}>
            <input
              className="input"
              type="number"
              value={pending?.llm?.llm_max_retry_attempts ?? 5}
              onChange={(e) => setField(['llm', 'llm_max_retry_attempts'], Number(e.target.value))}
              disabled={maxRetriesReadOnly}
            />
          </Field>
        </div>
        <ToggleField
          label="Limit tokens per minute"
          hint="Throttles requests on this server to stay under provider rate limits."
          envMeta={getEnvHint('llm.llm_enable_token_rate_limiting')}
          checked={!!pending?.llm?.llm_enable_token_rate_limiting}
          onChange={(checked) => setField(['llm', 'llm_enable_token_rate_limiting'], checked)}
          disabled={tokenRateLimitReadOnly}
        />
        <div className="grid gap-5 sm:grid-cols-2">
          <Field
            label="Max input tokens per call (optional)"
            hint="Leave blank for no limit."
            envMeta={getEnvHint('llm.llm_max_input_tokens_per_call')}
          >
            <input
              className="input"
              type="number"
              value={pending?.llm?.llm_max_input_tokens_per_call ?? ''}
              onChange={(e) =>
                setField(['llm', 'llm_max_input_tokens_per_call'], numberOrNull(e.target.value))
              }
              disabled={maxInputPerCallReadOnly}
            />
          </Field>
          <Field
            label="Max input tokens per minute (optional)"
            hint="Used when token limiting is on. Leave blank to use the model's default limit."
            envMeta={getEnvHint('llm.llm_max_input_tokens_per_minute')}
          >
            <input
              className="input"
              type="number"
              value={pending?.llm?.llm_max_input_tokens_per_minute ?? ''}
              onChange={(e) =>
                setField(['llm', 'llm_max_input_tokens_per_minute'], numberOrNull(e.target.value))
              }
              disabled={maxInputPerMinReadOnly}
            />
          </Field>
        </div>
      </Section>

      <SaveButton
        onSave={handleSave}
        isPending={isSaving}
        disabled={Boolean(classifierValidationError)}
      />

      <datalist id="llm-model-datalist">
        {LLM_MODEL_ALIASES.map((m) => (
          <option key={m} value={m} />
        ))}
      </datalist>
    </div>
  );
}
