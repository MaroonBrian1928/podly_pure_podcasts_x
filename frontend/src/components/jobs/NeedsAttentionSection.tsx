import { useState } from 'react';
import { Link } from 'react-router-dom';
import type { FailedJobItem } from '../../types';
import { formatBackendDateTime } from '../../utils/datetime';
import { CloseIcon } from '../icons';

const LONG_ERROR_THRESHOLD = 160;

interface NeedsAttentionSectionProps {
  items: FailedJobItem[];
  total: number;
  loadingMore: boolean;
  error: string | null;
  notice?: string | null;
  retryingJobs: Set<string>;
  dismissingJobs: Set<string>;
  retryingAll: boolean;
  dismissingAll: boolean;
  onDismissNotice: () => void;
  onRetry: (item: FailedJobItem) => void;
  onDismiss: (jobId: string) => void;
  onRetryAll: () => void;
  onDismissAll: () => void;
  onLoadMore: () => void;
}

function failureMessage(item: FailedJobItem): string {
  return item.error_message?.trim() || item.step_name?.trim() || 'Processing failed';
}

// Jobs that crash store the error as their step name; it shows once, as the error.
function formatFailedStep(item: FailedJobItem): string | null {
  const step = item.step_name?.trim();
  const stepName = step === failureMessage(item) ? undefined : step;
  const hasStepNumber = item.step > 0 && item.total_steps > 0;
  if (hasStepNumber && stepName) {
    return `Step ${item.step}/${item.total_steps} · ${stepName}`;
  }
  if (stepName) {
    return stepName;
  }
  if (hasStepNumber) {
    return `Step ${item.step}/${item.total_steps}`;
  }
  return null;
}

function isLongError(message: string): boolean {
  return message.length > LONG_ERROR_THRESHOLD || message.includes('\n');
}

export function NeedsAttentionSection({
  items,
  total,
  loadingMore,
  error,
  notice,
  retryingJobs,
  dismissingJobs,
  retryingAll,
  dismissingAll,
  onDismissNotice,
  onRetry,
  onDismiss,
  onRetryAll,
  onDismissAll,
  onLoadMore,
}: NeedsAttentionSectionProps) {
  const [expandedErrors, setExpandedErrors] = useState<Set<string>>(new Set());

  const displayCount = Math.max(total, items.length);
  const hasFailures = displayCount > 0;
  if (!hasFailures && !error && !notice) {
    return null;
  }

  const bulkBusy = retryingAll || dismissingAll;

  const toggleError = (jobId: string) => {
    setExpandedErrors((prev) => {
      const next = new Set(prev);
      if (next.has(jobId)) {
        next.delete(jobId);
      } else {
        next.add(jobId);
      }
      return next;
    });
  };

  return (
    <section
      aria-label="Needs attention"
      className="rounded-lg border border-red-200 bg-surface shadow-sm overflow-hidden"
    >
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-red-200 bg-red-50 px-4 py-3">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <h2 className="text-base font-semibold text-gray-900">Needs attention</h2>
            {hasFailures && (
              <span className="inline-flex items-center rounded-full bg-red-100 px-2 py-0.5 text-xs font-semibold tabular-nums text-red-800">
                {displayCount}
              </span>
            )}
          </div>
          {hasFailures && (
            <p className="text-xs text-gray-600">
              Episodes whose latest processing job failed and has not been dismissed.
            </p>
          )}
        </div>

        {hasFailures && (
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={onRetryAll}
              disabled={bulkBusy || items.length === 0}
              className="btn btn-primary btn-sm"
            >
              {retryingAll ? 'Retrying all…' : 'Retry all'}
            </button>
            <button
              type="button"
              onClick={onDismissAll}
              disabled={bulkBusy || items.length === 0}
              className="btn btn-secondary btn-sm text-red-700 disabled:text-gray-600"
            >
              {dismissingAll ? 'Dismissing all…' : 'Dismiss all'}
            </button>
          </div>
        )}
      </div>

      {error && (
        <div className="border-b border-red-200 bg-red-50 px-4 py-2 text-xs text-red-700">
          {error}
        </div>
      )}

      {notice && (
        <div className="flex items-start justify-between gap-2 border-b border-blue-200 bg-blue-50 px-4 py-2 text-xs text-blue-800">
          <span className="min-w-0 break-words">{notice}</span>
          <button
            type="button"
            onClick={onDismissNotice}
            className="flex-shrink-0 rounded p-1 transition-colors hover:bg-blue-100 focus-visible:ring-2 focus-visible:ring-blue-500"
            aria-label="Dismiss notice"
          >
            <CloseIcon className="h-4 w-4" />
          </button>
        </div>
      )}

      <ul className="divide-y divide-gray-200">
        {items.map((item) => {
          const isRetrying = retryingJobs.has(item.job_id) || retryingAll;
          const isDismissing = dismissingJobs.has(item.job_id) || dismissingAll;
          const rowBusy = isRetrying || isDismissing;
          const rawError = failureMessage(item);
          const failedStep = formatFailedStep(item);
          const expandable = isLongError(rawError);
          const isExpanded = expandedErrors.has(item.job_id);
          const failedTimestamp = item.failed_at ?? item.completed_at ?? item.created_at;

          return (
            <li
              key={item.job_id}
              className="flex flex-col gap-3 px-4 py-3 sm:flex-row sm:items-start sm:justify-between"
            >
              <div className="min-w-0 flex-1 space-y-1.5">
                <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs">
                  <span className="font-medium text-gray-600 truncate max-w-[16rem]">
                    {item.feed_title || 'Unknown feed'}
                  </span>
                  {failedStep && (
                    <span className="inline-flex items-center rounded bg-red-100 px-1.5 py-0.5 text-[11px] font-medium text-red-800 [overflow-wrap:anywhere]">
                      {failedStep}
                    </span>
                  )}
                  <span className="text-gray-600 tabular-nums">
                    {formatBackendDateTime(failedTimestamp)}
                  </span>
                  <span className="inline-flex items-center rounded bg-gray-100 px-1.5 py-0.5 text-[11px] font-medium tabular-nums text-gray-700">
                    {item.attempt_count} {item.attempt_count === 1 ? 'attempt' : 'attempts'}
                  </span>
                </div>

                <div className="text-sm font-semibold text-gray-900 break-words">
                  {item.feed_id != null ? (
                    <Link
                      to={`/feeds/${item.feed_id}`}
                      className="text-gray-900 hover:text-blue-600 hover:underline"
                    >
                      {item.post_title || 'Untitled episode'}
                    </Link>
                  ) : (
                    <span>{item.post_title || 'Untitled episode'}</span>
                  )}
                </div>

                <div className="text-xs text-red-700">
                  <p
                    className={
                      expandable && !isExpanded
                        ? 'line-clamp-2 [overflow-wrap:anywhere]'
                        : 'whitespace-pre-wrap [overflow-wrap:anywhere]'
                    }
                  >
                    {rawError}
                  </p>
                  {expandable && (
                    <button
                      type="button"
                      onClick={() => toggleError(item.job_id)}
                      className="mt-1 text-xs font-medium text-blue-700 hover:underline"
                    >
                      {isExpanded ? 'Show less' : 'Show more'}
                    </button>
                  )}
                </div>
              </div>

              <div className="flex shrink-0 items-center gap-2 sm:pt-0.5">
                <button
                  type="button"
                  onClick={() => onRetry(item)}
                  disabled={rowBusy}
                  className="btn btn-primary btn-sm"
                >
                  {isRetrying ? 'Retrying…' : 'Retry'}
                </button>
                <button
                  type="button"
                  onClick={() => onDismiss(item.job_id)}
                  disabled={rowBusy}
                  className="btn btn-secondary btn-sm"
                >
                  {isDismissing ? 'Dismissing…' : 'Dismiss'}
                </button>
              </div>
            </li>
          );
        })}
      </ul>

      {items.length < displayCount && (
        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-gray-200 bg-gray-50 px-4 py-2.5 text-xs text-gray-600">
          <span className="tabular-nums">
            Showing {items.length} of {displayCount} failed episodes
          </span>
          <button
            type="button"
            onClick={onLoadMore}
            disabled={loadingMore}
            className="btn btn-secondary btn-sm"
          >
            {loadingMore ? 'Loading…' : 'Load more'}
          </button>
        </div>
      )}
    </section>
  );
}
