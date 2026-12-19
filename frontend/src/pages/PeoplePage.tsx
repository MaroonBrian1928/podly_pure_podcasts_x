import { useQuery } from '@tanstack/react-query';
import { Link } from 'react-router-dom';
import { peopleApi } from '../services/peopleApi';
import { formatDate, formatDuration, plural } from '../components/people/peopleFormat';

/** Everyone recognised in the shows you can access. */
export default function PeoplePage() {
  const { data, isLoading, isError, refetch } = useQuery({
    queryKey: ['people', 60],
    queryFn: () => peopleApi.list(60),
  });

  return (
    <div className="space-y-4">
      <div>
        <h1 className="text-xl font-semibold text-gray-900">People</h1>
        <p className="text-sm text-gray-600">People Podly has identified by voice in your shows.</p>
      </div>
      {isLoading && <p className="text-sm text-gray-500">Loading people…</p>}
      {isError && (
        <div className="rounded-lg border border-red-200 bg-red-50 p-4 text-sm text-red-700">
          Could not load people.{' '}
          <button type="button" className="underline" onClick={() => void refetch()}>
            Try again
          </button>
        </div>
      )}
      {data && data.length === 0 && (
        <div className="rounded-lg border border-gray-200 bg-surface p-6 text-center text-sm text-gray-600">
          Podly hasn't identified anyone in your shows yet.
        </div>
      )}
      {data && data.length > 0 && (
        <ul className="space-y-2">
          {data.map((person) => (
            <li key={person.identity_id}>
              <Link
                to={`/people/${person.identity_id}`}
                className="flex min-h-11 flex-wrap items-center justify-between gap-x-4 gap-y-1 rounded-lg border border-gray-200 bg-surface px-4 py-3 hover:bg-gray-50"
              >
                <span className="font-medium text-gray-900">{person.name}</span>
                <span className="text-xs text-gray-500 tabular-nums">
                  {plural(person.episode_count, 'episode')} · {plural(person.feed_count, 'show')} ·{' '}
                  {formatDuration(person.speaking_seconds)}
                  {person.last_appearance ? ` · last ${formatDate(person.last_appearance)}` : ''}
                </span>
              </Link>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
