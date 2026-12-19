import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Link, useParams } from 'react-router-dom';
import MinSecondsFilter from '../components/people/MinSecondsFilter';
import MonthBars from '../components/people/MonthBars';
import PersonSpeechSearch from '../components/people/PersonSpeechSearch';
import {
  formatDate,
  formatDuration,
  formatPercent,
  plural,
} from '../components/people/peopleFormat';
import { peopleApi } from '../services/peopleApi';

function Tile({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <div className="rounded-lg border border-gray-200 bg-surface px-4 py-3">
      <div className="text-xs text-gray-500">{label}</div>
      <div className="mt-1 text-lg font-semibold tabular-nums text-gray-900">{value}</div>
      {hint && <div className="mt-0.5 text-xs text-gray-500">{hint}</div>}
    </div>
  );
}

/** One person: their episodes, speaking analytics and searchable speech. */
export default function PersonPage() {
  const { identityId } = useParams();
  const id = Number(identityId);
  const valid = Number.isInteger(id) && id > 0;
  const [minSeconds, setMinSeconds] = useState(60);

  const { data, isLoading, isError, error, refetch } = useQuery({
    queryKey: ['person', id, minSeconds],
    queryFn: () => peopleApi.get(id, minSeconds),
    enabled: valid,
    placeholderData: (previous) => previous,
    retry: false,
  });

  if (!valid) return <p className="text-sm text-gray-600">Person not found.</p>;

  const status = (error as { response?: { status?: number } } | null)?.response?.status;
  if (isError && status === 404) {
    return (
      <div className="space-y-3">
        <Link to="/people" className="text-sm text-blue-600 hover:underline">
          ← People
        </Link>
        <p className="text-sm text-gray-600">Person not found.</p>
      </div>
    );
  }

  const totals = data?.analytics.totals;
  const coverage = data?.analytics.coverage;

  return (
    <div className="space-y-5">
      <div className="space-y-1">
        <Link to="/people" className="inline-flex min-h-11 items-center text-sm text-blue-600 hover:underline sm:min-h-0">
          ← People
        </Link>
        <h1 className="text-xl font-semibold text-gray-900">{data?.identity.name ?? 'Person'}</h1>
      </div>

      <MinSecondsFilter value={minSeconds} onChange={setMinSeconds} />

      {isLoading && <p className="text-sm text-gray-500">Loading…</p>}
      {isError && (
        <div className="rounded-lg border border-red-200 bg-red-50 p-4 text-sm text-red-700">
          Could not load this person.{' '}
          <button type="button" className="underline" onClick={() => void refetch()}>
            Try again
          </button>
        </div>
      )}

      {data && totals && (
        <>
          <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
            <Tile label="Episodes" value={String(totals.episodes)} />
            <Tile label="Shows" value={String(totals.feeds)} />
            <Tile label="Speaking time" value={formatDuration(totals.speaking_seconds)} />
            <Tile
              label="Speech removed"
              value={totals.removed_share === null ? '–' : formatPercent(totals.removed_share)}
              hint={
                totals.removed_share === null
                  ? 'No cut data yet'
                  : `${formatDuration(totals.removed_seconds)} in ${plural(totals.removed_known_episodes, 'episode')}`
              }
            />
          </div>
          {coverage && coverage.episodes_with_voices < coverage.processed_episodes && (
            <p className="text-xs text-gray-500">
              Voices are recognised in {coverage.episodes_with_voices} of{' '}
              {plural(coverage.processed_episodes, 'processed episode')}, so counts may be incomplete.
            </p>
          )}

          <section className="space-y-2 rounded-lg border border-gray-200 bg-surface p-4">
            <h2 className="text-sm font-semibold uppercase tracking-wide text-gray-600">
              Speaking time by month
            </h2>
            <MonthBars months={data.analytics.by_month} />
          </section>

          {data.analytics.co_speakers.length > 0 && (
            <section className="space-y-2 rounded-lg border border-gray-200 bg-surface p-4">
              <h2 className="text-sm font-semibold uppercase tracking-wide text-gray-600">
                Often appears with
              </h2>
              <ul className="flex flex-wrap gap-2">
                {data.analytics.co_speakers.map((other) => (
                  <li key={other.identity_id}>
                    <Link
                      to={`/people/${other.identity_id}`}
                      className="inline-flex min-h-11 items-center rounded-full border border-gray-200 px-3 text-sm text-gray-800 hover:bg-gray-50 sm:min-h-0 sm:py-1"
                    >
                      {other.name}
                      <span className="ml-2 text-xs text-gray-500 tabular-nums">
                        {plural(other.shared_episodes, 'episode')}
                      </span>
                    </Link>
                  </li>
                ))}
              </ul>
            </section>
          )}

          <section className="space-y-2">
            <h2 className="text-sm font-semibold uppercase tracking-wide text-gray-600">Episodes</h2>
            {data.appearances.length === 0 ? (
              <div className="rounded-lg border border-gray-200 bg-surface p-6 text-center text-sm text-gray-500">
                No episodes at this minimum speaking time.
              </div>
            ) : (
              <ul className="space-y-2">
                {data.appearances.map((a) => (
                  <li key={a.post_id}>
                    <Link
                      to={`/feeds/${a.feed_id}`}
                      className="block min-h-11 rounded-lg border border-gray-200 bg-surface px-4 py-3 hover:bg-gray-50"
                    >
                      <div className="font-medium text-gray-900 break-words">{a.post_title}</div>
                      <div className="text-xs text-gray-500">
                        {a.feed_title ?? 'Unknown show'} · {formatDate(a.release_date)}
                      </div>
                      <div className="mt-1 flex flex-wrap gap-x-4 text-xs text-gray-600 tabular-nums">
                        <span>Speaks {formatDuration(a.speaking_seconds)}</span>
                        <span>{formatPercent(a.share)} of speech</span>
                        {a.removed_seconds !== null && (
                          <span>{formatDuration(a.removed_seconds)} removed</span>
                        )}
                      </div>
                    </Link>
                  </li>
                ))}
              </ul>
            )}
          </section>
        </>
      )}

      <PersonSpeechSearch identityId={id} />
    </div>
  );
}
