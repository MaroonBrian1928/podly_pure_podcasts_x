import { useEffect, useId, useMemo, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Link } from 'react-router-dom';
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

// One transcript line is often two seconds, and MP3 seeks can land a second
// or two off; pad playback so the line is still heard.
const LEAD_IN_SECONDS = 1;
const TAIL_SECONDS = 1.5;
const MIN_PLAY_SECONDS = 4;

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
    processed_start: Math.max(0, result.processed_start - LEAD_IN_SECONDS),
    processed_end: Math.max(
      result.processed_end + TAIL_SECONDS,
      result.processed_start + MIN_PLAY_SECONDS
    ),
    duration_seconds: Math.max(
      result.processed_end - result.processed_start + LEAD_IN_SECONDS + TAIL_SECONDS,
      MIN_PLAY_SECONDS
    ),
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
export default function PersonSpeechSearch({
  identityId,
  onActiveChange,
}: {
  identityId: number;
  /** Told whether a search is showing results, so the page can make room for them. */
  onActiveChange?: (active: boolean) => void;
}) {
  const inputId = useId();
  const [input, setInput] = useState('');
  const [debounced, setDebounced] = useState('');
  const player = useClipPlayer();
  const { stopClip } = player;

  const changeInput = (value: string) => {
    stopClip();
    setInput(value);
  };

  useEffect(() => {
    const handle = window.setTimeout(() => {
      // The old results stay playable until now.
      stopClip();
      setDebounced(input.trim());
    }, DEBOUNCE_MS);
    return () => window.clearTimeout(handle);
  }, [input, stopClip]);

  const active = debounced.length >= MIN_CHARS;
  const { data, isFetching, isError } = useQuery({
    queryKey: ['person-speech', identityId, debounced],
    queryFn: () => speechSearchApi.search(identityId, debounced),
    enabled: active,
  });

  const groups = useMemo(() => groupByEpisode(data?.results ?? []), [data]);

  useEffect(() => {
    onActiveChange?.(active);
  }, [active, onActiveChange]);

  return (
    <section className="space-y-3">
      <div>
        <label htmlFor={inputId} className="block text-sm font-medium text-gray-900">
          Search transcripts
        </label>
        <div className="mt-1 flex gap-2">
          <input
            id={inputId}
            type="text"
            inputMode="search"
            autoComplete="off"
            value={input}
            onChange={e => changeInput(e.target.value)}
            maxLength={100}
            enterKeyHint="search"
            className="input w-full text-base sm:text-sm"
          />
          {input && (
            <button
              type="button"
              onClick={() => changeInput('')}
              className="btn btn-secondary shrink-0"
            >
              Clear
            </button>
          )}
        </div>
      </div>

      {input.trim().length > 0 && !active && (
        <p className="text-sm text-gray-500">Enter at least {MIN_CHARS} characters.</p>
      )}
      {active && data && !isError && groups.length > 0 && (
        <p className="text-sm text-gray-600">
          <span className="tabular-nums">{data.results.length}</span>
          {data.truncated ? '+' : ''} {data.results.length === 1 ? 'match' : 'matches'} in{' '}
          <span className="tabular-nums">{groups.length}</span>{' '}
          {groups.length === 1 ? 'episode' : 'episodes'}
        </p>
      )}
      {active && isFetching && !data && <p className="text-sm text-gray-500">Searching…</p>}
      {active && isError && (
        <p role="alert" className="text-sm text-red-600">
          Search failed. Try again.
        </p>
      )}
      {active && data && !isError && groups.length === 0 && (
        <p className="text-sm text-gray-500">No matches.</p>
      )}

      {active && !isError && groups.length > 0 && (
        <div className={isFetching ? 'space-y-4 opacity-60' : 'space-y-4'}>
          {groups.map(group => (
            <div key={group[0].post_id}>
              <p className="break-words text-sm font-medium text-gray-900">
                <Link
                  to={`/feeds/${group[0].feed_id}?episode=${encodeURIComponent(group[0].post_guid)}`}
                  className="hover:underline"
                >
                  {group[0].post_title}
                </Link>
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
                          {result.cut ? 'Cut as ad' : 'Not playable'}
                        </span>
                      )}
                      <div className="min-w-0 flex-1">
                        <p className="break-words text-sm text-gray-900">
                          <Highlighted text={result.text} query={debounced} />
                        </p>
                        <p className="mt-0.5 text-xs tabular-nums text-gray-500">
                          {formatTimestamp(clip ? result.processed_start! : result.original_start)}
                          {clip && result.approximate && ' · timing approximate'}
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
              Showing the first {data.results.length} matches.
            </p>
          )}
        </div>
      )}
    </section>
  );
}
