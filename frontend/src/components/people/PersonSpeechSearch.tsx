import { useEffect, useId, useMemo, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { useClipPlayer } from '../../hooks/useClipPlayer';
import type { VoiceClip } from '../../services/api';
import { speechSearchApi, type SpeechSearchResult } from '../../services/speechSearchApi';

const MIN_CHARS = 2;
const DEBOUNCE_MS = 300;

function formatTimestamp(seconds: number): string {
  const total = Math.max(0, Math.floor(seconds));
  const hrs = Math.floor(total / 3600);
  const mins = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  if (hrs > 0) {
    return `${hrs}:${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
  }
  return `${mins}:${String(secs).padStart(2, '0')}`;
}

function formatDate(iso: string | null): string {
  if (!iso) return '';
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return iso.slice(0, 10);
  return parsed.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' });
}

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

function Highlighted({ text, query }: { text: string; query: string }) {
  const parts = text.split(new RegExp(`(${escapeRegExp(query)})`, 'gi'));
  return (
    <>
      {parts.map((part, idx) =>
        idx % 2 === 1 ? (
          <mark key={idx} className="rounded bg-yellow-100 px-0.5 text-gray-900">
            {part}
          </mark>
        ) : (
          <span key={idx}>{part}</span>
        )
      )}
    </>
  );
}

function toClip(result: SpeechSearchResult): VoiceClip | null {
  if (
    result.processed_start === null ||
    result.processed_end === null ||
    result.audio_url === null
  ) {
    return null;
  }
  return {
    post_id: result.post_id,
    post_guid: result.post_guid,
    post_title: result.post_title,
    feed_title: result.feed_title ?? '',
    speaker_label: '',
    original_start: result.original_start,
    original_end: result.original_end,
    processed_start: result.processed_start,
    processed_end: result.processed_end,
    duration_seconds: result.processed_end - result.processed_start,
    text: result.text,
    audio_url: result.audio_url,
    audio_available: true,
  };
}

function groupByEpisode(results: SpeechSearchResult[]): SpeechSearchResult[][] {
  const groups: SpeechSearchResult[][] = [];
  for (const result of results) {
    const last = groups[groups.length - 1];
    if (last && last[0].post_id === result.post_id) last.push(result);
    else groups.push([result]);
  }
  return groups;
}

/** Search what one person said across the episodes you can access. */
export default function PersonSpeechSearch({ identityId }: { identityId: number }) {
  const inputId = useId();
  const [input, setInput] = useState('');
  const [debounced, setDebounced] = useState('');
  const player = useClipPlayer();

  useEffect(() => {
    const handle = window.setTimeout(() => setDebounced(input.trim()), DEBOUNCE_MS);
    return () => window.clearTimeout(handle);
  }, [input]);

  const active = debounced.length >= MIN_CHARS;
  const { data, isFetching, isError } = useQuery({
    queryKey: ['person-speech', identityId, debounced],
    queryFn: () => speechSearchApi.search(identityId, debounced),
    enabled: active,
  });

  const groups = useMemo(() => groupByEpisode(data?.results ?? []), [data]);

  return (
    <section className="space-y-3">
      <div>
        <label htmlFor={inputId} className="block text-sm font-medium text-gray-900">
          Search what they said
        </label>
        <input
          id={inputId}
          type="search"
          value={input}
          onChange={e => setInput(e.target.value)}
          placeholder="A word or phrase"
          maxLength={100}
          className="mt-1 min-h-11 w-full rounded-md border border-gray-300 px-3 py-2 text-base focus:border-blue-500 focus:outline-none focus:ring-1 focus:ring-blue-500"
        />
      </div>

      {!active && (
        <p className="text-sm text-gray-500">
          Type at least {MIN_CHARS} characters to find every line they said containing it.
        </p>
      )}
      {active && isFetching && !data && <p className="text-sm text-gray-500">Searching…</p>}
      {active && isError && (
        <p role="alert" className="text-sm text-red-600">
          Search failed. Try again.
        </p>
      )}
      {active && data && !isError && groups.length === 0 && (
        <p className="text-sm text-gray-500">No matches for “{debounced}”.</p>
      )}

      {active && !isError && groups.length > 0 && (
        <div className={isFetching ? 'space-y-4 opacity-60' : 'space-y-4'}>
          {groups.map(group => (
            <div key={group[0].post_id}>
              <p className="break-words text-sm font-medium text-gray-900">
                {group[0].post_title}
              </p>
              <p className="text-xs text-gray-500">
                <span className="font-medium text-gray-800">{group[0].feed_title}</span>
                {group[0].release_date && ` · ${formatDate(group[0].release_date)}`}
              </p>
              <ul className="mt-1 divide-y divide-gray-200 border-y border-gray-200">
                {group.map(result => {
                  const clip = toClip(result);
                  const key = String(result.segment_id);
                  const playing = player.activeClipKey === key && player.isPlaying;
                  return (
                    <li key={key} className="flex items-start gap-3 py-3">
                      {clip ? (
                        <button
                          type="button"
                          onClick={() => player.playClip(key, clip)}
                          className="btn btn-secondary btn-sm min-h-11 min-w-[5.5rem] flex-shrink-0 justify-center sm:min-h-0"
                        >
                          {playing ? 'Pause' : 'Play'}
                        </button>
                      ) : (
                        <span className="min-w-[5.5rem] flex-shrink-0 text-xs text-gray-500">
                          {result.cut ? 'Cut from the episode' : 'Timing not available'}
                        </span>
                      )}
                      <div className="min-w-0 flex-1">
                        <p className="break-words text-sm text-gray-900">
                          <Highlighted text={result.text} query={debounced} />
                        </p>
                        <p className="mt-0.5 text-xs tabular-nums text-gray-500">
                          {formatTimestamp(clip ? result.processed_start! : result.original_start)}
                        </p>
                      </div>
                    </li>
                  );
                })}
              </ul>
            </div>
          ))}
          {data?.truncated && (
            <p className="text-xs text-gray-500">
              Showing the first {data.results.length} matches. Narrow your search to see more.
            </p>
          )}
        </div>
      )}
    </section>
  );
}
