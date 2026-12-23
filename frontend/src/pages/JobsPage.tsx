import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { jobsApi } from '../services/api';
import type {
  CleanupPreview,
  FailedJobItem,
  Job,
  JobManagerRun,
  JobManagerStatus,
} from '../types';
import { JobProgressBar } from '../components/JobProgress';
import {
  backendDateMs,
  formatBackendDateTime,
  formatEstimatedDuration,
  formatEtaTime,
} from '../utils/datetime';
import { useCascade } from '../hooks/useCascade';
import { JobCard } from '../components/jobs/JobCard';
import { NeedsAttentionSection } from '../components/jobs/NeedsAttentionSection';
import {
  reconcileJobs,
  reconcileValue,
} from '../components/jobs/reconcile';

const FAILED_QUEUE_PAGE_SIZE = 50;
const FAILED_QUEUE_MAX_PAGE_LIMIT = 200;
const RETRY_ALL_CAP = 100;

function RunStat({ label, value }: { label: string; value: number }) {
  return (
    <div>
      <div className="text-xs text-gray-600">{label}</div>
      <div className="mt-1 text-lg font-semibold tabular-nums text-gray-900">{value}</div>
    </div>
  );
}

const formatDateTime = formatBackendDateTime;

export default function JobsPage() {
  const queryClient = useQueryClient();
  const [jobs, setJobs] = useState<Job[]>([]);
  const [failedQueue, setFailedQueue] = useState<FailedJobItem[]>([]);
  const [failedQueueTotal, setFailedQueueTotal] = useState(0);
  const [failedQueueLoadingMore, setFailedQueueLoadingMore] = useState(false);
  const [failedQueueError, setFailedQueueError] = useState<string | null>(null);
  const [failedQueueNotice, setFailedQueueNotice] = useState<string | null>(null);
  const failedQueueLimitRef = useRef<number>(FAILED_QUEUE_PAGE_SIZE);
  // Only the response of the latest version may be shown; a newer request, a
  // retry or a dismiss raises it.
  const failedQueueVersionRef = useRef(0);
  const failedQueueRequestRef = useRef<Promise<void> | null>(null);
  const failedQueueReloadRef = useRef(false);
  const [retryingJobs, setRetryingJobs] = useState<Set<string>>(new Set());
  const [dismissingJobs, setDismissingJobs] = useState<Set<string>>(new Set());
  const [retryingAll, setRetryingAll] = useState(false);
  const [dismissingAll, setDismissingAll] = useState(false);
  const [managerStatus, setManagerStatus] = useState<JobManagerStatus | null>(null);
  const [statusError, setStatusError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [mode, setMode] = useState<'active' | 'all'>('active');
  const [cancellingJobs, setCancellingJobs] = useState<Set<string>>(new Set());
  const [cancellingQueued, setCancellingQueued] = useState(false);
  const previousHasActiveWork = useRef<boolean>(false);
  const previousTerminalCount = useRef<number | undefined>(undefined);
  const [cleanupPreview, setCleanupPreview] = useState<CleanupPreview | null>(null);
  const [cleanupLoading, setCleanupLoading] = useState(false);
  const [cleanupError, setCleanupError] = useState<string | null>(null);
  const [cleanupRunning, setCleanupRunning] = useState(false);
  const [cleanupMessage, setCleanupMessage] = useState<string | null>(null);
  const jobGridRef = useRef<HTMLDivElement>(null);
  useCascade(jobGridRef, { playKey: mode, ready: jobs.length > 0, pop: true });

  const loadStatus = useCallback(async () => {
    try {
      const data = await jobsApi.getJobManagerStatus();
      setManagerStatus(prev => reconcileValue(prev, data));
      setStatusError(null);
    } catch (e) {
      console.error('Failed to load job manager status:', e);
      setStatusError('Failed to load manager status');
    }
  }, []);

  const fetchFailedQueue = useCallback(async (isCurrent: () => boolean) => {
    try {
      const targetCount = Math.max(FAILED_QUEUE_PAGE_SIZE, failedQueueLimitRef.current);
      const collected: FailedJobItem[] = [];
      const seen = new Set<string>();
      let offset = 0;
      let total = 0;

      while (collected.length < targetCount) {
        const chunkLimit = Math.min(FAILED_QUEUE_MAX_PAGE_LIMIT, targetCount - collected.length);
        const data = await jobsApi.getFailedJobs(chunkLimit, offset);
        if (!isCurrent()) return;
        const chunk = Array.isArray(data?.items) ? data.items : [];
        total = typeof data?.total === 'number' ? data.total : offset + chunk.length;
        for (const item of chunk) {
          if (!seen.has(item.job_id)) {
            seen.add(item.job_id);
            collected.push(item);
          }
        }
        offset += chunk.length;
        if (chunk.length < chunkLimit || offset >= total) {
          break;
        }
      }

      if (total === 0) {
        failedQueueLimitRef.current = FAILED_QUEUE_PAGE_SIZE;
      }
      setFailedQueue(prev => reconcileValue(prev, collected));
      setFailedQueueTotal(total);
      queryClient.setQueryData(['jobs', 'failed-count'], { count: total });
      setFailedQueueError(null);
    } catch (e) {
      if (!isCurrent()) return;
      console.error('Failed to load failed jobs queue:', e);
      setFailedQueueError('Failed to load failed episodes');
    }
  }, [queryClient]);

  const discardFailedQueueResponses = useCallback(() => {
    failedQueueVersionRef.current += 1;
    failedQueueRequestRef.current = null;
    failedQueueReloadRef.current = false;
  }, []);

  // Runs one queue request, then the refresh that was asked for meanwhile.
  const runFailedQueueRequest = useCallback(
    (request: (isCurrent: () => boolean) => Promise<void>): Promise<void> => {
      failedQueueVersionRef.current += 1;
      const version = failedQueueVersionRef.current;
      const isCurrent = () => failedQueueVersionRef.current === version;
      const run = async () => {
        await request(isCurrent);
        while (isCurrent() && failedQueueReloadRef.current) {
          failedQueueReloadRef.current = false;
          await fetchFailedQueue(isCurrent);
        }
        if (isCurrent()) failedQueueRequestRef.current = null;
      };
      const running = run();
      failedQueueRequestRef.current = running;
      return running;
    },
    [fetchFailedQueue]
  );

  const loadFailedQueue = useCallback((): Promise<void> => {
    if (failedQueueRequestRef.current) {
      failedQueueReloadRef.current = true;
      return failedQueueRequestRef.current;
    }
    return runFailedQueueRequest(fetchFailedQueue);
  }, [fetchFailedQueue, runFailedQueueRequest]);

  const fetchMoreFailedQueue = useCallback(async (isCurrent: () => boolean) => {
    setFailedQueueLoadingMore(true);
    try {
      const data = await jobsApi.getFailedJobs(FAILED_QUEUE_PAGE_SIZE, failedQueue.length);
      if (!isCurrent()) return;
      const nextItems = Array.isArray(data?.items) ? data.items : [];
      const total = typeof data?.total === 'number' ? data.total : failedQueue.length + nextItems.length;
      const nextLoadedCount = failedQueue.length + nextItems.length;
      failedQueueLimitRef.current = Math.max(
        failedQueueLimitRef.current,
        nextLoadedCount
      );
      setFailedQueue(prev => {
        const seen = new Set(prev.map(item => item.job_id));
        const appended = nextItems.filter(item => !seen.has(item.job_id));
        return [...prev, ...appended];
      });
      setFailedQueueTotal(total);
      queryClient.setQueryData(['jobs', 'failed-count'], { count: total });
      setFailedQueueError(null);
    } catch (e) {
      if (!isCurrent()) return;
      console.error('Failed to load more failed jobs:', e);
      setFailedQueueError('Failed to load more failed episodes');
    } finally {
      setFailedQueueLoadingMore(false);
    }
  }, [failedQueue.length, queryClient]);

  const loadMoreFailedQueue = useCallback((): Promise<void> => {
    // The refresh this supersedes still has to happen.
    if (failedQueueRequestRef.current) failedQueueReloadRef.current = true;
    return runFailedQueueRequest(fetchMoreFailedQueue);
  }, [fetchMoreFailedQueue, runFailedQueueRequest]);

  const loadActive = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const data = await jobsApi.getActiveJobs(100);
      setJobs(prev => reconcileJobs(prev, data));
    } catch (e) {
      console.error('Failed to load active jobs:', e);
      setError('Failed to load jobs');
    } finally {
      setLoading(false);
    }
  }, []);

  const loadAll = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const data = await jobsApi.getAllJobs(200);
      setJobs(prev => reconcileJobs(prev, data));
    } catch (e) {
      console.error('Failed to load all jobs:', e);
      setError('Failed to load jobs');
    } finally {
      setLoading(false);
    }
  }, []);

  // Background refetch of the visible jobs list (no spinner, no error
  // surfaces) so the polling effect can keep job rows fresh without making
  // the manual "Refresh" button look like it's in flight.
  const silentLoadJobs = useCallback(async () => {
    try {
      const data =
        mode === 'active'
          ? await jobsApi.getActiveJobs(100)
          : await jobsApi.getAllJobs(200);
      setJobs(prev => reconcileJobs(prev, data));
    } catch (e) {
      console.error('Background jobs refresh failed:', e);
    }
  }, [mode]);

  const loadCleanupPreview = useCallback(async () => {
    setCleanupLoading(true);
    try {
      const data = await jobsApi.getCleanupPreview();
      setCleanupPreview(data);
      setCleanupError(null);
    } catch (e) {
      console.error('Failed to load cleanup preview:', e);
      setCleanupError('Failed to load cleanup preview');
    } finally {
      setCleanupLoading(false);
    }
  }, []);

  const refresh = useCallback(async () => {
    await Promise.all([
      loadStatus(),
      loadFailedQueue(),
      mode === 'active' ? loadActive() : loadAll(),
      loadCleanupPreview(),
    ]);
  }, [mode, loadActive, loadAll, loadStatus, loadFailedQueue, loadCleanupPreview]);

  const retryFailedJob = useCallback(
    async (item: FailedJobItem) => {
      setRetryingJobs(prev => new Set(prev).add(item.job_id));
      setFailedQueueError(null);
      setFailedQueueNotice(null);
      try {
        const result = await jobsApi.retryFailedJob(item.job_id);
        discardFailedQueueResponses();
        if (result.status !== 'started' && result.status !== 'running') {
          setFailedQueueNotice(
            `Not retried: ${item.post_title || item.post_guid} · ${result.message || result.status}`
          );
        }
        await refresh();
      } catch (e) {
        console.error('Failed to retry job:', e);
        setFailedQueueError(
          `Failed to retry "${item.post_title || item.post_guid}": ${
            e instanceof Error ? e.message : 'Unknown error'
          }`
        );
      } finally {
        setRetryingJobs(prev => {
          const next = new Set(prev);
          next.delete(item.job_id);
          return next;
        });
      }
    },
    [discardFailedQueueResponses, refresh]
  );

  const dismissFailedJob = useCallback(
    async (jobId: string) => {
      setDismissingJobs(prev => new Set(prev).add(jobId));
      setFailedQueueError(null);
      setFailedQueueNotice(null);
      try {
        await jobsApi.dismissJob(jobId);
        discardFailedQueueResponses();
        await refresh();
      } catch (e) {
        console.error('Failed to dismiss job:', e);
        setFailedQueueError(
          `Failed to dismiss job: ${e instanceof Error ? e.message : 'Unknown error'}`
        );
      } finally {
        setDismissingJobs(prev => {
          const next = new Set(prev);
          next.delete(jobId);
          return next;
        });
      }
    },
    [discardFailedQueueResponses, refresh]
  );

  const retryAllFailedJobs = useCallback(async () => {
    const count = Math.max(failedQueueTotal, failedQueue.length);
    if (failedQueue.length === 0) {
      return;
    }
    const newest = failedQueue[0];
    const cutoff = {
      before_at: newest.failed_at ?? newest.completed_at ?? newest.created_at,
      before_job_id: newest.job_id,
      limit: RETRY_ALL_CAP,
    };
    const confirmMessage =
      count > RETRY_ALL_CAP
        ? `Retry up to ${RETRY_ALL_CAP} of ${count} failed episodes?`
        : `Retry all ${count} failed episode${count === 1 ? '' : 's'}?`;
    if (!window.confirm(confirmMessage)) {
      return;
    }
    setRetryingAll(true);
    setFailedQueueError(null);
    setFailedQueueNotice(null);
    try {
      const result = await jobsApi.retryAllFailedJobs(cutoff);
      discardFailedQueueResponses();
      const failed = result.could_not_start ?? [];
      const omitted = Math.max(0, result.could_not_start_count - failed.length);
      const details = failed.map(item => `${item.post_guid}: ${item.reason}`).join('; ');
      setFailedQueueNotice(
        `${result.retried_count} retried, ${result.could_not_start_count} couldn't be started.${details ? ` ${details}` : ''}${omitted > 0 ? ` Plus ${omitted} more.` : ''}${result.remaining_count > 0 ? ` ${result.remaining_count} still in the queue.` : ''}`
      );
      await refresh();
    } catch (e) {
      console.error('Failed to retry all failed jobs:', e);
      setFailedQueueError(
        `Failed to retry all failed episodes: ${
          e instanceof Error ? e.message : 'Unknown error'
        }`
      );
    } finally {
      setRetryingAll(false);
    }
  }, [discardFailedQueueResponses, failedQueue, failedQueueTotal, refresh]);

  const dismissAllFailedJobs = useCallback(async () => {
    const count = Math.max(failedQueueTotal, failedQueue.length);
    if (failedQueue.length === 0) {
      return;
    }
    const newest = failedQueue[0];
    const cutoff = {
      before_at: newest.failed_at ?? newest.completed_at ?? newest.created_at,
      before_job_id: newest.job_id,
    };
    const confirmMessage = `Dismiss all ${count} failed episode${count === 1 ? '' : 's'}? This only hides these failures from Needs attention; future failures will still appear.`;
    if (!window.confirm(confirmMessage)) {
      return;
    }
    setDismissingAll(true);
    setFailedQueueError(null);
    setFailedQueueNotice(null);
    try {
      await jobsApi.dismissAllFailedJobs(cutoff);
      discardFailedQueueResponses();
      await refresh();
    } catch (e) {
      console.error('Failed to dismiss all failed jobs:', e);
      setFailedQueueError(
        `Failed to dismiss all failed episodes: ${
          e instanceof Error ? e.message : 'Unknown error'
        }`
      );
    } finally {
      setDismissingAll(false);
    }
  }, [discardFailedQueueResponses, failedQueue, failedQueueTotal, refresh]);

  const cancelJob = useCallback(
    async (jobId: string) => {
      setCancellingJobs(prev => new Set(prev).add(jobId));
      try {
        await jobsApi.cancelJob(jobId);
        await refresh();
      } catch (e) {
        setError(`Failed to cancel job: ${e instanceof Error ? e.message : 'Unknown error'}`);
      } finally {
        setCancellingJobs(prev => {
          const newSet = new Set(prev);
          newSet.delete(jobId);
          return newSet;
        });
      }
    },
    [refresh]
  );

  const cancelAllQueuedJobs = useCallback(async () => {
    const queuedCount =
      managerStatus?.run?.queued_jobs ??
      jobs.filter(job => job.status === 'pending').length;
    if (queuedCount <= 0) {
      return;
    }

    const confirmMessage = `Cancel all ${queuedCount} queued job${queuedCount === 1 ? '' : 's'}?`;
    if (!window.confirm(confirmMessage)) {
      return;
    }

    const queuedVisibleJobIds = jobs
      .filter(job => job.status === 'pending')
      .map(job => job.job_id);

    setCancellingQueued(true);
    setCancellingJobs(prev => {
      const next = new Set(prev);
      queuedVisibleJobIds.forEach(id => next.add(id));
      return next;
    });

    try {
      await jobsApi.cancelQueuedJobs();
      setError(null);
      await refresh();
    } catch (e) {
      setError(
        `Failed to cancel queued jobs: ${
          e instanceof Error ? e.message : 'Unknown error'
        }`
      );
    } finally {
      setCancellingQueued(false);
      setCancellingJobs(prev => {
        const next = new Set(prev);
        queuedVisibleJobIds.forEach(id => next.delete(id));
        return next;
      });
    }
  }, [jobs, managerStatus?.run?.queued_jobs, refresh]);

  const runCleanupNow = useCallback(async () => {
    setCleanupRunning(true);
    setCleanupError(null);
    setCleanupMessage(null);
    try {
      const result = await jobsApi.runCleanupJob();
      if (result.status === 'disabled') {
        setCleanupMessage(result.message ?? 'Cleanup is disabled.');
        return;
      }
      if (result.status !== 'ok') {
        setCleanupError(result.message ?? 'Cleanup job failed');
        return;
      }
      const removed = result.removed_posts ?? 0;
      const remaining = result.remaining_candidates ?? 0;
      const removedText = `Cleanup removed ${removed} episode${removed === 1 ? '' : 's'}.`;
      const remainingText =
        remaining > 0
          ? ` ${remaining} episode${remaining === 1 ? '' : 's'} still eligible.`
          : '';
      setCleanupMessage(`${removedText}${remainingText}`);
      await refresh();
    } catch (e) {
      console.error('Failed to run cleanup job:', e);
      setCleanupError('Failed to run cleanup job');
    } finally {
      setCleanupRunning(false);
    }
  }, [refresh]);

  const run: JobManagerRun | null = managerStatus?.run ?? null;
  const hasActiveWork = run ? run.queued_jobs + run.running_jobs > 0 : false;

  useEffect(() => {
    void loadStatus();
    void loadFailedQueue();
    void loadActive();
    void loadCleanupPreview();
  }, [loadActive, loadStatus, loadFailedQueue, loadCleanupPreview]);

  useEffect(() => {
    const runData = managerStatus?.run;
    const terminalCount = runData
      ? runData.completed_jobs + runData.failed_jobs + runData.skipped_jobs
      : undefined;
    if (
      terminalCount !== undefined &&
      previousTerminalCount.current !== undefined &&
      terminalCount > previousTerminalCount.current
    ) {
      void loadFailedQueue();
    }
    previousTerminalCount.current = terminalCount;
  }, [
    managerStatus?.run,
    loadFailedQueue,
  ]);

  useEffect(() => {
    if (!hasActiveWork) {
      return undefined;
    }

    // `/api/job-manager/status` stays purely on the read-only Rust sidecar;
    // `/api/jobs/active` and `/api/jobs/all` include estimates from the
    // selected Rust or Python job listing path.
    const interval = setInterval(() => {
      void silentLoadJobs();
      void loadStatus();
    }, 1000);

    return () => clearInterval(interval);
  }, [hasActiveWork, loadStatus, silentLoadJobs]);

  useEffect(() => {
    if (!hasActiveWork && previousHasActiveWork.current) {
      void refresh();
    }
    previousHasActiveWork.current = hasActiveWork;
  }, [hasActiveWork, refresh]);

  const queuedJobsCount =
    run?.queued_jobs ?? jobs.filter(job => job.status === 'pending').length;
  const retentionDays = cleanupPreview?.retention_days ?? null;
  const cleanupDisabled = retentionDays === null || retentionDays <= 0;
  const cleanupEligibleCount = cleanupPreview?.count ?? 0;

  // Derive the cumulative queue summary directly from the active jobs'
  // server-computed estimates so `/api/job-manager/status` never runs a
  // duplicate estimator pass on the same 1s tick. Because pending jobs arrive
  // newest-first and the worker runs FIFO, the newest pending job carries the
  // full-queue finish ETA even when pagination truncates older pending rows.
  const queueSummary = useMemo(() => {
    const active = Array.from(new Map(jobs.filter(
      job =>
        (job.status === 'running' || job.status === 'pending') &&
        (job.estimated_remaining_seconds != null || job.eta_at != null || job.is_overrun),
    ).map(job => [job.job_id, job] as const)).values());
    if (active.length === 0) {
      return null;
    }
    if (active.length === 1 && active[0].status === 'running' && active[0].is_overrun) {
      return { overrunOnly: true as const, remainingText: '', etaTimeText: '', isRough: true };
    }
    let sumRemaining = 0;
    let latestEtaIso: string | null = null;
    let latestEtaMs = -Infinity;
    let isRough = false;
    for (const job of active) {
      if (typeof job.estimated_remaining_seconds === 'number') {
        sumRemaining += job.estimated_remaining_seconds;
      }
      const etaMs = backendDateMs(job.eta_at);
      if (Number.isFinite(etaMs) && etaMs > latestEtaMs) {
        latestEtaMs = etaMs;
        latestEtaIso = job.eta_at ?? null;
      }
      if (job.estimate_basis === 'fallback' || job.is_overrun) {
        isRough = true;
      }
    }
    const wallRemaining = Number.isFinite(latestEtaMs)
      ? Math.max(sumRemaining, Math.max(0, (latestEtaMs - Date.now()) / 1000))
      : sumRemaining;
    return {
      overrunOnly: false as const,
      remainingText: formatEstimatedDuration(wallRemaining),
      etaTimeText: latestEtaIso ? formatEtaTime(latestEtaIso) : '',
      isRough,
    };
  }, [jobs]);

  return (
    <div className="space-y-4">
      <h1 className="text-2xl font-semibold text-gray-900">Jobs</h1>
      <NeedsAttentionSection
        items={failedQueue}
        total={failedQueueTotal}
        loadingMore={failedQueueLoadingMore}
        error={failedQueueError}
        notice={failedQueueNotice}
        retryingJobs={retryingJobs}
        dismissingJobs={dismissingJobs}
        retryingAll={retryingAll}
        dismissingAll={dismissingAll}
        onDismissNotice={() => { setFailedQueueNotice(null); }}
        onRetry={(item) => { void retryFailedJob(item); }}
        onDismiss={(jobId) => { void dismissFailedJob(jobId); }}
        onRetryAll={() => { void retryAllFailedJobs(); }}
        onDismissAll={() => { void dismissAllFailedJobs(); }}
        onLoadMore={() => { void loadMoreFailedQueue(); }}
      />
      <div className="rounded-lg border border-gray-200 bg-surface p-4 shadow-sm">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h2 className="text-base font-semibold text-gray-900">Jobs Manager</h2>
            <p className="text-xs text-gray-600">
              {run
                ? hasActiveWork
                  ? `Processing · Last update ${formatDateTime(run.updated_at)}`
                  : `Idle · Last activity ${formatDateTime(run.updated_at)}`
                : 'Jobs Manager has not started yet.'}
            </p>
          </div>
          {queueSummary ? (
            <div
              className="flex flex-wrap items-center gap-2 rounded-md border border-gray-200 bg-gray-50 px-3 py-1.5 text-xs text-gray-800"
              data-testid="queue-eta-summary"
            >
              {queueSummary.overrunOnly ? (
                <span className="text-amber-700">Taking longer than usual</span>
              ) : (
                <>
                  <span className="text-gray-600">Queue total:</span>
                  <span className="font-mono font-medium tabular-nums text-gray-900">
                    {queueSummary.remainingText}
                  </span>
                  {queueSummary.etaTimeText ? (
                    <>
                      <span className="text-gray-400" aria-hidden="true">·</span>
                      <span className="font-mono tabular-nums text-gray-900">
                        ETA {queueSummary.etaTimeText}
                      </span>
                    </>
                  ) : null}
                  {queueSummary.isRough ? (
                    <span
                      className="inline-flex items-center rounded bg-amber-100 px-1.5 py-0.5 text-[11px] font-medium text-amber-800"
                      title="Rough estimate — at least one queued job lacks history or episode duration"
                    >
                      rough
                    </span>
                  ) : null}
                </>
              )}
            </div>
          ) : null}
        </div>

        {statusError && (
          <div className="mt-2 text-xs text-red-600">{statusError}</div>
        )}

        {run ? (
          <>
            <div className="mt-4 grid grid-cols-2 gap-3 sm:grid-cols-5">
              <RunStat label="Queued" value={run.queued_jobs} />
              <RunStat label="Running" value={run.running_jobs} />
              <RunStat label="Completed" value={run.completed_jobs} />
              <RunStat label="Skipped" value={run.skipped_jobs} />
              <RunStat label="Failed" value={run.failed_jobs} />
            </div>
            {run.total_jobs > 0 ? (
              <div className="mt-4 space-y-1">
                <JobProgressBar value={run.progress_percentage} />
                <div className="text-xs text-gray-600">
                  {run.completed_jobs} completed · {run.skipped_jobs} skipped · {run.failed_jobs} failed of {run.total_jobs} jobs
                </div>
              </div>
            ) : (
              <p className="mt-4 text-sm text-gray-600">
                {run.counters_reset_at
                  ? `No jobs have run since ${formatDateTime(run.counters_reset_at)}.`
                  : 'No jobs have run yet.'}
              </p>
            )}
            <div className="mt-3 text-xs text-gray-600">
              Trigger: <span className="font-medium text-gray-700">{run.trigger}</span>
            </div>
            {run.counters_reset_at && run.total_jobs > 0 ? (
              <div className="mt-1 text-xs text-gray-600">
                Stats since {formatDateTime(run.counters_reset_at)}
              </div>
            ) : null}
          </>
        ) : null}
      </div>

      <div className="rounded-lg border border-gray-200 bg-surface p-4 shadow-sm">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h2 className="text-base font-semibold text-gray-900">Post Cleanup</h2>
            <p className="text-xs text-gray-600">
              {cleanupDisabled
                ? 'Cleanup is disabled while retention days are unset or zero.'
                : `Episodes older than ${retentionDays} day${retentionDays === 1 ? '' : 's'} will be removed.`}
            </p>
          </div>
        </div>

        {cleanupError && (
          <div className="mt-2 text-xs text-red-600">{cleanupError}</div>
        )}
        {cleanupMessage && (
          <div className="mt-2 text-xs text-green-700">{cleanupMessage}</div>
        )}

        <div className="mt-4 grid grid-cols-1 gap-3 sm:grid-cols-3">
          <div>
            <div className="text-xs text-gray-600">Retention</div>
            <div className="text-sm font-medium text-gray-900">
              {cleanupDisabled ? 'Disabled' : `${retentionDays} day${retentionDays === 1 ? '' : 's'}`}
            </div>
          </div>
          <div>
            <div className="text-xs text-gray-600">Eligible episodes</div>
            <div className="text-sm font-medium tabular-nums text-gray-900">
              {cleanupLoading ? 'Loading…' : cleanupEligibleCount}
            </div>
          </div>
          <div>
            <div className="text-xs text-gray-600">Cutoff date</div>
            {cleanupPreview?.cutoff_utc ? (
              <div className="text-sm font-medium text-gray-900">{formatDateTime(cleanupPreview.cutoff_utc)}</div>
            ) : (
              <div className="text-sm text-gray-600">—</div>
            )}
          </div>
        </div>

        <div className="mt-4 flex flex-wrap items-center justify-between gap-3">
          <div className="text-xs text-gray-600">
            Includes completed jobs and non-whitelisted episodes with release dates older than the retention window.
          </div>
          <button
            onClick={() => { void runCleanupNow(); }}
            disabled={cleanupRunning || cleanupDisabled || cleanupLoading}
            className="btn btn-secondary"
          >
            {cleanupRunning ? 'Running cleanup…' : 'Run cleanup now'}
          </button>
        </div>
      </div>

      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="text-xl font-semibold text-gray-900">{mode === 'active' ? 'Active Jobs' : 'All Jobs'}</h2>
          <p className="text-sm text-gray-600">
            {mode === 'active'
              ? 'Queued and running jobs, ordered by priority.'
              : 'All jobs ordered by priority (running/pending first).'}
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <button
            onClick={() => { void cancelAllQueuedJobs(); }}
            className="btn btn-secondary text-red-700 disabled:text-gray-600"
            disabled={loading || cancellingQueued || queuedJobsCount <= 0}
          >
            {cancellingQueued
              ? 'Cancelling queued…'
              : `Cancel queued${queuedJobsCount > 0 ? ` (${queuedJobsCount})` : ''}`}
          </button>
          <button
            onClick={() => { void refresh(); }}
            className="btn btn-secondary"
            disabled={loading}
          >
            {loading ? 'Refreshing…' : 'Refresh'}
          </button>
          {mode === 'active' ? (
            <button
              onClick={async () => { setMode('all'); await loadStatus(); await loadAll(); await loadCleanupPreview(); }}
              className="btn btn-secondary"
              disabled={loading}
            >
              Load all jobs
            </button>
          ) : (
            <button
              onClick={async () => { setMode('active'); await loadStatus(); await loadActive(); await loadCleanupPreview(); }}
              className="btn btn-secondary"
              disabled={loading}
            >
              Show active only
            </button>
          )}
        </div>
      </div>

      {error && (
        <div className="rounded border border-red-200 bg-red-50 p-3 text-sm text-red-800">{error}</div>
      )}

      {jobs.length === 0 && !loading ? (
        <div className="text-sm text-gray-600">No jobs to display.</div>
      ) : null}

      <div ref={jobGridRef} className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
        {jobs.map((job) => (
          <JobCard
            key={job.job_id}
            job={job}
            isCancelling={cancellingJobs.has(job.job_id)}
            onCancel={cancelJob}
          />
        ))}
      </div>
    </div>
  );
}
