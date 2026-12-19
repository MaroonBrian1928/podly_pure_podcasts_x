import type { PersonAnalytics } from '../../services/peopleApi';
import { formatDuration, formatMonth } from './peopleFormat';

/** Speaking time per month as labelled CSS bars. */
export default function MonthBars({ months }: { months: PersonAnalytics['by_month'] }) {
  if (months.length === 0) {
    return <p className="text-sm text-gray-500">No dated episodes to chart.</p>;
  }
  const max = Math.max(...months.map((m) => m.speaking_seconds), 1);
  return (
    <ul className="space-y-2" aria-label="Speaking time by month">
      {months.map((m) => (
        <li key={m.month} className="grid grid-cols-[4.5rem_1fr_auto] items-center gap-2 text-xs">
          <span className="text-gray-600">{formatMonth(m.month)}</span>
          <span className="h-3 overflow-hidden rounded bg-gray-100" aria-hidden="true">
            <span
              className="block h-full rounded bg-blue-500"
              style={{ width: `${Math.max(2, (m.speaking_seconds / max) * 100)}%` }}
            />
          </span>
          <span className="tabular-nums text-gray-700">{formatDuration(m.speaking_seconds)}</span>
        </li>
      ))}
    </ul>
  );
}
