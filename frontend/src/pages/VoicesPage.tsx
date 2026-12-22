import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { toast } from 'react-hot-toast';
import NameAssignForm from '../components/NameAssignForm';
import {
  voicesApi,
  type VoiceAppearance,
  type VoiceClip,
  type VoiceIdentityEntry,
  type VoiceReviewCard,
  type VoiceUnknownGroupCard,
} from '../services/api';

type ActiveTab = 'review' | 'catalogue';
type CatalogueView = 'identity' | 'feed';

function formatSeconds(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds <= 0) return '0s';
  if (seconds < 60) return `${Math.round(seconds)}s`;
  const hours = Math.floor(seconds / 3600);
  const mins = Math.floor((seconds % 3600) / 60);
  const secs = Math.round(seconds % 60);
  if (hours > 0) return `${hours}h ${mins}m`;
  return `${mins}m ${secs}s`;
}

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
  if (!iso) return '-';
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return iso.slice(0, 10);
  return parsed.toLocaleDateString(undefined, {
    year: 'numeric',
    month: 'short',
    day: 'numeric',
  });
}

function pluralize(count: number, singular: string, plural?: string): string {
  return `${count} ${count === 1 ? singular : (plural ?? `${singular}s`)}`;
}

function statusBadgeClass(status: string | null): string {
  switch (status) {
    case 'verified':
      return 'border-green-200 bg-green-50 text-green-700';
    case 'auto':
      return 'border-blue-200 bg-blue-50 text-blue-700';
    case 'review':
      return 'border-amber-200 bg-amber-50 text-amber-700';
    default:
      return 'border-gray-200 bg-gray-100 text-gray-600';
  }
}

interface ClipPlayerState {
  activeClipKey: string | null;
  isPlaying: boolean;
  progress: number;
  playClip: (clipKey: string, clip: VoiceClip) => void;
  stopClip: () => void;
}

const NOOP_PLAYER: ClipPlayerState = {
  activeClipKey: null,
  isPlaying: false,
  progress: 0,
  playClip: () => {},
  stopClip: () => {},
};

function useClipPlayer(): ClipPlayerState {
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const activeBoundsRef = useRef<{ start: number; end: number } | null>(null);
  const requestRef = useRef(0);
  const cancelLoadRef = useRef<(() => void) | null>(null);
  const [activeClipKey, setActiveClipKey] = useState<string | null>(null);
  const [isPlaying, setIsPlaying] = useState(false);
  const [progress, setProgress] = useState(0);

  // Drops a clip that is still loading or starting; its late events are ignored.
  const cancelRequest = useCallback(() => {
    requestRef.current += 1;
    cancelLoadRef.current?.();
    cancelLoadRef.current = null;
  }, []);

  const stopClip = useCallback(() => {
    cancelRequest();
    if (audioRef.current) {
      audioRef.current.pause();
    }
    activeBoundsRef.current = null;
    setActiveClipKey(null);
    setIsPlaying(false);
    setProgress(0);
  }, [cancelRequest]);

  useEffect(() => {
    const audio = new Audio();
    audio.preload = 'metadata';
    audioRef.current = audio;

    const handleTimeUpdate = () => {
      const bounds = activeBoundsRef.current;
      if (!bounds) return;
      const span = Math.max(0.1, bounds.end - bounds.start);
      const elapsed = audio.currentTime - bounds.start;
      setProgress(Math.max(0, Math.min(1, elapsed / span)));
      if (audio.currentTime >= bounds.end) {
        audio.pause();
        setIsPlaying(false);
        setProgress(1);
      }
    };

    const handleEnded = () => {
      setIsPlaying(false);
      setProgress(1);
    };

    const handleError = () => {
      setIsPlaying(false);
      toast.error('Could not play processed audio clip');
    };

    audio.addEventListener('timeupdate', handleTimeUpdate);
    audio.addEventListener('ended', handleEnded);
    audio.addEventListener('error', handleError);

    return () => {
      cancelRequest();
      audio.pause();
      audio.removeEventListener('timeupdate', handleTimeUpdate);
      audio.removeEventListener('ended', handleEnded);
      audio.removeEventListener('error', handleError);
      audioRef.current = null;
    };
  }, [cancelRequest]);

  const playClip = useCallback(
    (clipKey: string, clip: VoiceClip) => {
      const audio = audioRef.current;
      if (!audio) return;

      cancelRequest();
      if (activeClipKey === clipKey && isPlaying) {
        audio.pause();
        setIsPlaying(false);
        return;
      }

      const request = requestRef.current;
      activeBoundsRef.current = {
        start: clip.processed_start,
        end: clip.processed_end,
      };
      setActiveClipKey(clipKey);
      setProgress(0);

      const startPlayback = () => {
        try {
          audio.currentTime = clip.processed_start;
        } catch {
          // Some browsers throw before metadata is ready; loadedmetadata handles it.
        }
        void audio
          .play()
          .then(() => {
            if (requestRef.current === request) setIsPlaying(true);
          })
          .catch(() => {
            if (requestRef.current !== request) return;
            setIsPlaying(false);
            toast.error('Browser blocked audio playback');
          });
      };

      const targetSrc = new URL(clip.audio_url, window.location.origin).href;
      if (audio.src !== targetSrc) {
        audio.pause();
        audio.src = clip.audio_url;
        const onLoaded = () => {
          audio.removeEventListener('loadedmetadata', onLoaded);
          cancelLoadRef.current = null;
          startPlayback();
        };
        audio.addEventListener('loadedmetadata', onLoaded);
        cancelLoadRef.current = () => {
          audio.removeEventListener('loadedmetadata', onLoaded);
          // Without a source the aborted load raises no error event, and
          // playing the same clip again starts a fresh load.
          audio.removeAttribute('src');
          audio.load();
        };
        audio.load();
      } else {
        startPlayback();
      }
    },
    [activeClipKey, cancelRequest, isPlaying]
  );

  return { activeClipKey, isPlaying, progress, playClip, stopClip };
}

function CardClips({ card, player }: {
  card: VoiceReviewCard | VoiceUnknownGroupCard;
  player: ClipPlayerState;
}) {
  const [requested, setRequested] = useState(false);
  const { data, isFetching, isError, refetch } = useQuery({
    queryKey: ['voices', 'clips', card.voiceprint_ids],
    queryFn: () => voicesApi.getCardClips(card.voiceprint_ids),
    enabled: requested,
  });
  const clips = card.clips ?? data;
  if (clips) return <ClipList cardId={card.card_id} clips={clips} player={player} />;
  return (
    <button
      type="button"
      className="text-sm font-medium text-blue-600 hover:underline disabled:opacity-50"
      disabled={isFetching}
      onClick={() => isError ? void refetch() : setRequested(true)}
    >
      {isFetching ? 'Loading clips…' : isError ? 'Retry loading clips' : 'Listen to clips'}
    </button>
  );
}

function ClipList({
  cardId,
  clips,
  player,
}: {
  cardId: string;
  clips: VoiceClip[];
  player: ClipPlayerState;
}) {
  if (clips.length === 0) {
    return (
      <div className="rounded-md border border-dashed border-gray-200 px-3 py-2 text-xs text-gray-500">
        No non-ad transcript clips available for this speaker yet.
      </div>
    );
  }

  return (
    <ul className="divide-y divide-gray-200 border-y border-gray-200">
      {clips.map((clip, idx) => {
        const clipKey = `${cardId}-clip-${idx}`;
        const isCurrent = player.activeClipKey === clipKey;
        const playing = isCurrent && player.isPlaying;
        const pct = isCurrent ? Math.round(player.progress * 100) : 0;

        return (
          <li key={clipKey} className="space-y-2 py-3">
            <div className="flex items-start gap-3">
              <button
                type="button"
                disabled={!clip.audio_available}
                onClick={() => player.playClip(clipKey, clip)}
                className="btn btn-secondary btn-sm min-h-11 min-w-[5.5rem] flex-shrink-0 justify-center sm:min-h-0 disabled:opacity-50"
                title={
                  clip.audio_available
                    ? 'Play clip from processed episode audio'
                    : 'Processed audio file is not on disk'
                }
              >
                {playing ? 'Pause' : 'Play'}{' '}
                <span className="tabular-nums">
                  ({Math.round(clip.duration_seconds)}s)
                </span>
              </button>
              <div className="min-w-0 flex-1">
                <p className="line-clamp-2 break-words text-sm font-medium text-gray-900">
                  {clip.post_title}
                </p>
                <p className="mt-0.5 text-xs text-gray-500">
                  <span className="font-medium text-gray-800">{clip.feed_title}</span>
                  {' · '}
                  {clip.speaker_label}
                  {' · '}
                  <span className="tabular-nums">
                    {formatTimestamp(clip.processed_start)}–
                    {formatTimestamp(clip.processed_end)}
                  </span>
                  {!clip.audio_available && ' · audio unavailable'}
                </p>
              </div>
            </div>
            {isCurrent && (
              <div className="h-1 w-full overflow-hidden rounded-full bg-gray-200">
                <div
                  className="h-full bg-blue-600 transition-all duration-150"
                  style={{ width: `${pct}%` }}
                />
              </div>
            )}
            <p className="text-sm leading-relaxed text-gray-700 sm:text-xs">
              “{clip.text}”
            </p>
          </li>
        );
      })}
    </ul>
  );
}

function showNames(items: { feed_title: string }[]): string[] {
  return [...new Set(items.map((item) => item.feed_title).filter(Boolean))];
}

// Which show a voice belongs to is the first thing to scan for, so it sits
// directly under each card heading rather than in clip metadata.
function ShowLine({ shows, episodes }: { shows: string[]; episodes: number }) {
  return (
    <p className="mt-1 text-sm text-gray-800">
      <span className="font-medium">{shows.length ? shows.join(', ') : 'Unknown show'}</span>
      <span className="text-gray-500"> · {pluralize(episodes, 'episode')}</span>
    </p>
  );
}

function MatchChip({ status, score }: { status: string | null; score: number | null }) {
  return (
    <span
      className={`inline-flex items-center whitespace-nowrap rounded-full border px-2 py-0.5 text-[11px] font-medium ${statusBadgeClass(status)}`}
    >
      {status ?? 'unknown'}
      {score !== null ? ` · ${score.toFixed(2)}` : ''}
    </span>
  );
}

interface AppearanceRow {
  voiceprint_id: number;
  feed_title: string;
  post_title: string;
  release_date: string | null;
  speaker_label: string;
  talk_seconds: number;
  match_status: string | null;
  match_score: number | null;
  identity_name?: string;
}

// A table from sm up; on phones a stacked list, so the episode, its show and
// the match stay visible together instead of scrolling sideways.
interface RowCheck {
  player: ClipPlayerState;
  busy: boolean;
  onReject: (voiceprintIds: number[]) => void;
}

// Clips load on first play so a long catalogue costs nothing until it's used.
function useAppearanceClips(voiceprintId: number, player: ClipPlayerState) {
  const [clips, setClips] = useState<VoiceClip[] | null>(null);
  const [index, setIndex] = useState(0);
  const [loading, setLoading] = useState(false);
  const clipKey = (i: number) => `appearance-${voiceprintId}-${i}`;
  const playing = clips !== null && player.activeClipKey === clipKey(index) && player.isPlaying;

  const play = async (step = 0) => {
    let list = clips;
    if (list === null) {
      setLoading(true);
      try {
        list = (await voicesApi.getVoiceprintClips(voiceprintId)).clips;
        setClips(list);
      } catch {
        toast.error('Could not load clips for this appearance');
        return;
      } finally {
        setLoading(false);
      }
    }
    if (list.length === 0) {
      toast.error('No clean clip found for this speaker in the processed audio');
      return;
    }
    const next = (index + step) % list.length;
    setIndex(next);
    player.playClip(clipKey(next), list[next]);
  };

  return { clips, index, loading, playing, play };
}

function CheckControls({
  row,
  check,
  clipState,
}: {
  row: AppearanceRow;
  check: RowCheck;
  clipState: ReturnType<typeof useAppearanceClips>;
}) {
  const { clips, loading, playing, play } = clipState;
  const label = loading ? 'Loading…' : playing ? 'Pause' : 'Play';
  return (
    <div className="flex flex-wrap items-center justify-end gap-1.5">
      <button
        type="button"
        onClick={() => void play()}
        disabled={loading}
        aria-label={`${label} ${row.speaker_label} in ${row.post_title}`}
        className="btn btn-secondary btn-sm min-h-11 sm:min-h-0"
      >
        {label}
      </button>
      {clips !== null && clips.length > 1 && (
        <button
          type="button"
          onClick={() => void play(1)}
          aria-label={`Next clip from ${row.post_title}`}
          className="btn btn-secondary btn-sm min-h-11 sm:min-h-0"
        >
          Next
        </button>
      )}
      {row.match_status === 'auto' && (
        <button
          type="button"
          disabled={check.busy}
          onClick={() => {
            check.player.stopClip();
            check.onReject([row.voiceprint_id]);
          }}
          className="btn btn-secondary btn-sm min-h-11 sm:min-h-0"
        >
          Not this person
        </button>
      )}
    </div>
  );
}

function ClipQuote({ clipState }: { clipState: ReturnType<typeof useAppearanceClips> }) {
  const { clips, index } = clipState;
  if (!clips || clips.length === 0) return null;
  return (
    <p className="mt-1 break-words text-xs text-gray-500">
      “{clips[index].text}”
      {clips.length > 1 && (
        <span className="tabular-nums"> · {index + 1}/{clips.length}</span>
      )}
    </p>
  );
}

function AppearanceListItem({
  row,
  lead,
  check,
}: {
  row: AppearanceRow;
  lead: string;
  check?: RowCheck;
}) {
  const clipState = useAppearanceClips(row.voiceprint_id, check?.player ?? NOOP_PLAYER);
  return (
    <li className="px-4 py-3">
      <p className="break-words text-sm font-medium text-gray-900">{row.post_title}</p>
      <p className="mt-0.5 text-xs text-gray-500">
        <span className="font-medium text-gray-800">{lead}</span>
        {' · '}
        {formatDate(row.release_date)}
      </p>
      <div className="mt-1.5 flex items-center justify-between gap-2 text-xs text-gray-500">
        <span className="tabular-nums">
          {row.speaker_label} · {formatSeconds(row.talk_seconds)}
        </span>
        <MatchChip status={row.match_status} score={row.match_score} />
      </div>
      {check && (
        <>
          <ClipQuote clipState={clipState} />
          <div className="mt-2">
            <CheckControls row={row} check={check} clipState={clipState} />
          </div>
        </>
      )}
    </li>
  );
}

function AppearanceTableRow({
  row,
  lead,
  leadIsShow,
  check,
}: {
  row: AppearanceRow;
  lead: string;
  leadIsShow: boolean;
  check?: RowCheck;
}) {
  const clipState = useAppearanceClips(row.voiceprint_id, check?.player ?? NOOP_PLAYER);
  return (
    <tr className="align-top hover:bg-gray-50">
      <td
        className={
          leadIsShow ? 'px-4 py-2 text-gray-700' : 'px-4 py-2 font-medium text-gray-900'
        }
      >
        {lead}
      </td>
      <td
        className={
          leadIsShow ? 'px-4 py-2 font-medium text-gray-900' : 'px-4 py-2 text-gray-800'
        }
      >
        {row.post_title}
        {check && <ClipQuote clipState={clipState} />}
      </td>
      <td className="whitespace-nowrap px-4 py-2 text-gray-600">
        {formatDate(row.release_date)}
      </td>
      <td className="px-4 py-2 font-mono text-xs text-gray-600">{row.speaker_label}</td>
      <td className="px-4 py-2 text-right tabular-nums text-gray-700">
        {formatSeconds(row.talk_seconds)}
      </td>
      <td className="px-4 py-2 text-right">
        <MatchChip status={row.match_status} score={row.match_score} />
      </td>
      {check && (
        <td className="px-4 py-2">
          <CheckControls row={row} check={check} clipState={clipState} />
        </td>
      )}
    </tr>
  );
}

const desktopQuery = '(min-width: 40rem)';
function subscribeDesktop(onChange: () => void) {
  const query = window.matchMedia(desktopQuery);
  query.addEventListener('change', onChange);
  return () => query.removeEventListener('change', onChange);
}

function AppearanceRows({
  rows,
  lead,
  check,
}: {
  rows: AppearanceRow[];
  lead: 'show' | 'identity';
  check?: RowCheck;
}) {
  const desktop = useSyncExternalStore(subscribeDesktop, () => window.matchMedia(desktopQuery).matches);
  const [expanded, setExpanded] = useState(false);
  const visibleRows = expanded ? rows : rows.slice(0, 10);
  const leadLabel = lead === 'show' ? 'Show' : 'Identity';
  const leadValue = (row: AppearanceRow) =>
    lead === 'show' ? row.feed_title : row.identity_name ?? '';
  return (
    <>
      {!desktop ? (
        <ul className="divide-y divide-gray-200">
          {visibleRows.map((row) => (
            <AppearanceListItem
              key={row.voiceprint_id}
              row={row}
              lead={leadValue(row)}
              check={check}
            />
          ))}
        </ul>
      ) : (
        <div className="overflow-x-auto">
          <table className="min-w-full divide-y divide-gray-200 text-sm">
            <thead>
              <tr className="bg-gray-50/50 text-left text-xs font-medium text-gray-600">
                <th className="px-4 py-2">{leadLabel}</th>
                <th className="px-4 py-2">Episode</th>
                <th className="px-4 py-2">Date</th>
                <th className="px-4 py-2">Label</th>
                <th className="px-4 py-2 text-right">Talk time</th>
                <th className="px-4 py-2 text-right">Match</th>
                {check && (
                  <th className="px-4 py-2 text-right">
                    <span className="sr-only">Listen</span>
                  </th>
                )}
              </tr>
            </thead>
            <tbody className="divide-y divide-gray-200">
              {visibleRows.map((row) => (
                <AppearanceTableRow
                  key={row.voiceprint_id}
                  row={row}
                  lead={leadValue(row)}
                  leadIsShow={lead === 'show'}
                  check={check}
                />
              ))}
            </tbody>
          </table>
        </div>
      )}
      {rows.length > 10 && (
        <button
          type="button"
          className="px-4 py-2 text-sm font-medium text-blue-600 hover:underline"
          aria-expanded={expanded}
          onClick={() => setExpanded(!expanded)}
        >
          {expanded ? 'Show fewer' : `Show all ${rows.length} appearances`}
        </button>
      )}
    </>
  );
}

function ReviewVoiceCard({
  card,
  identities,
  player,
  busy,
  onAssign,
  onReject,
}: {
  card: VoiceReviewCard;
  identities: { id: number; name: string }[];
  player: ClipPlayerState;
  busy: boolean;
  onAssign: (voiceprintIds: number[], name: string) => void;
  onReject: (voiceprintIds: number[]) => void;
}) {
  const appearance = card.appearances[0];

  return (
    <div className="rounded-lg border border-gray-200 bg-surface p-4 space-y-3">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="text-sm font-semibold text-gray-900">
              {card.suggested_identity_name
                ? `Suggested: ${card.suggested_identity_name}`
                : 'Needs review'}
            </h3>
            <span
              className={`inline-flex items-center rounded-full border px-2 py-0.5 text-[11px] font-medium ${statusBadgeClass('review')}`}
            >
              review
              {card.match_score !== null ? ` · ${card.match_score.toFixed(2)}` : ''}
            </span>
          </div>
          {appearance && (
            <>
              <ShowLine shows={showNames(card.appearances)} episodes={card.appearances.length} />
              <p className="mt-0.5 break-words text-xs text-gray-500">
                {appearance.post_title} · {appearance.speaker_label} ·{' '}
                <span className="tabular-nums">{formatSeconds(appearance.talk_seconds)}</span>
              </p>
            </>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {card.suggested_identity_name && (
            <button
              type="button"
              disabled={busy}
              onClick={() =>
                onAssign(card.voiceprint_ids, card.suggested_identity_name!)
              }
              className="btn btn-primary btn-sm min-h-11 sm:min-h-0"
            >
              Confirm {card.suggested_identity_name}
            </button>
          )}
          <button
            type="button"
            disabled={busy}
            onClick={() => onReject(card.voiceprint_ids)}
            className="btn btn-secondary btn-sm min-h-11 sm:min-h-0"
          >
            Not this person
          </button>
        </div>
      </div>

      <CardClips card={card} player={player} />

      <NameAssignForm
        identities={identities}
        voiceprintIds={card.voiceprint_ids}
        busy={busy}
        placeholder="Or assign a different name…"
        submitLabel="Assign"
        submitClassName="btn btn-secondary btn-sm"
        onAssign={onAssign}
      />
    </div>
  );
}

function UnknownGroupCard({
  card,
  identities,
  player,
  busy,
  onAssign,
}: {
  card: VoiceUnknownGroupCard;
  identities: { id: number; name: string }[];
  player: ClipPlayerState;
  busy: boolean;
  onAssign: (voiceprintIds: number[], name: string) => void;
}) {
  const [expanded, setExpanded] = useState(false);

  return (
    <div className="rounded-lg border border-gray-200 bg-surface p-4 space-y-3">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="text-sm font-semibold text-gray-900">
              Unknown voice #{card.group_number}
            </h3>
            <span className="inline-flex items-center rounded-full border border-gray-200 bg-gray-100 px-2 py-0.5 text-[11px] font-medium text-gray-600">
              {pluralize(card.voiceprint_ids.length, 'voiceprint')}
            </span>
          </div>
          <ShowLine shows={showNames(card.appearances)} episodes={card.episode_count} />
          {card.appearances.length > 0 && (
            <button
              type="button"
              onClick={() => setExpanded((v) => !v)}
              aria-expanded={expanded}
              className="mt-1 min-h-11 text-xs text-blue-600 hover:underline sm:min-h-0"
            >
              {expanded ? 'Hide appearances' : 'Show appearances'}
            </button>
          )}
        </div>
      </div>

      {expanded && (
        <ul className="divide-y divide-gray-100 rounded-md border border-gray-200 text-xs">
          {card.appearances.map((app) => (
            <li
              key={app.voiceprint_id}
              className="flex flex-col gap-0.5 px-3 py-2 sm:flex-row sm:items-center sm:justify-between sm:gap-2"
            >
              <span className="break-words text-gray-900">
                <span className="font-medium">{app.feed_title}</span> · {app.post_title}
              </span>
              <span className="tabular-nums text-gray-500">
                {app.speaker_label} · {formatSeconds(app.talk_seconds)} ·{' '}
                {formatDate(app.release_date)}
              </span>
            </li>
          ))}
        </ul>
      )}

      <CardClips card={card} player={player} />

      <NameAssignForm
        identities={identities}
        voiceprintIds={card.voiceprint_ids}
        busy={busy}
        placeholder="Type a name or pick an existing person…"
        submitLabel="Assign & Match"
        submitClassName="btn btn-primary btn-sm"
        onAssign={onAssign}
      />
    </div>
  );
}

function IdentityCatalogueCard({
  identity,
  allIdentities,
  busy,
  player,
  onReject,
  onRename,
  onMerge,
}: {
  identity: VoiceIdentityEntry;
  allIdentities: VoiceIdentityEntry[];
  busy: boolean;
  player: ClipPlayerState;
  onReject: (voiceprintIds: number[]) => void;
  onRename: (identityId: number, newName: string) => void;
  onMerge: (sourceId: number, targetId: number) => void;
}) {
  const [renaming, setRenaming] = useState(false);
  const [renameValue, setRenameValue] = useState(identity.name);
  const [merging, setMerging] = useState(false);
  const [mergeTargetId, setMergeTargetId] = useState('');

  const otherIdentities = allIdentities.filter((other) => other.id !== identity.id);

  const handleRenameSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = renameValue.trim();
    if (!trimmed || trimmed === identity.name) {
      setRenaming(false);
      return;
    }
    onRename(identity.id, trimmed);
    setRenaming(false);
  };

  const handleMergeSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    const targetId = Number(mergeTargetId);
    if (!Number.isFinite(targetId) || targetId <= 0) return;
    onMerge(identity.id, targetId);
    setMerging(false);
    setMergeTargetId('');
  };

  return (
    <div className="rounded-lg border border-gray-200 bg-surface overflow-hidden">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-gray-200 px-4 py-3">
        <div>
          <h3 className="text-base font-semibold text-gray-900">{identity.name}</h3>
          <p className="text-xs text-gray-500">
            {pluralize(identity.appearance_count, 'appearance')} ·{' '}
            {pluralize(identity.feed_count, 'show')} ·{' '}
            {formatSeconds(identity.total_talk_seconds)} total talk time
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            disabled={busy}
            onClick={() => {
              setRenameValue(identity.name);
              setRenaming((v) => !v);
              setMerging(false);
            }}
            className="btn btn-secondary btn-sm"
          >
            Rename
          </button>
          {otherIdentities.length > 0 && (
            <button
              type="button"
              disabled={busy}
              onClick={() => {
                setMerging((v) => !v);
                setRenaming(false);
              }}
              className="btn btn-secondary btn-sm"
            >
              Merge
            </button>
          )}
        </div>
      </div>

      {renaming && (
        <form
          onSubmit={handleRenameSubmit}
          className="flex flex-wrap items-center gap-2 border-b border-gray-200 bg-gray-50 px-4 py-2.5"
        >
          <input
            type="text"
            value={renameValue}
            onChange={(e) => setRenameValue(e.target.value)}
            className="input flex-1 min-w-[12rem] text-sm"
            placeholder="New identity name"
          />
          <button
            type="submit"
            disabled={busy || !renameValue.trim()}
            className="btn btn-primary btn-sm"
          >
            Save name
          </button>
          <button
            type="button"
            onClick={() => setRenaming(false)}
            className="btn btn-secondary btn-sm"
          >
            Cancel
          </button>
        </form>
      )}

      {merging && (
        <form
          onSubmit={handleMergeSubmit}
          className="flex flex-wrap items-center gap-2 border-b border-gray-200 bg-gray-50 px-4 py-2.5"
        >
          <span className="text-xs text-gray-600">
            Merge “{identity.name}” into:
          </span>
          <select
            value={mergeTargetId}
            onChange={(e) => setMergeTargetId(e.target.value)}
            className="input text-sm"
          >
            <option value="">Select target identity…</option>
            {otherIdentities.map((target) => (
              <option key={target.id} value={target.id}>
                {target.name} ({pluralize(target.appearance_count, 'appearance')})
              </option>
            ))}
          </select>
          <button
            type="submit"
            disabled={busy || !mergeTargetId}
            className="btn btn-primary btn-sm"
          >
            Merge identities
          </button>
          <button
            type="button"
            onClick={() => setMerging(false)}
            className="btn btn-secondary btn-sm"
          >
            Cancel
          </button>
        </form>
      )}

      {identity.appearances.length === 0 ? (
        <div className="px-4 py-3 text-xs text-gray-500">
          No verified or auto-matched appearances yet.
        </div>
      ) : (
        <AppearanceRows
          rows={identity.appearances}
          lead="show"
          check={{ player, busy, onReject }}
        />
      )}
    </div>
  );
}

const PAGE_SIZE = 20;

export default function VoicesPage() {
  const queryClient = useQueryClient();
  const player = useClipPlayer();
  const [offset, setOffset] = useState(0);
  const queueTop = useRef<HTMLDivElement>(null);
  function changePage(nextOffset: number) {
    player.stopClip();
    queueTop.current?.scrollIntoView({ block: 'start' });
    setOffset(nextOffset);
  }

  const [activeTab, setActiveTab] = useState<ActiveTab>('review');
  const [catalogueView, setCatalogueView] = useState<CatalogueView>('identity');
  const [selectedFeedId, setSelectedFeedId] = useState<string>('');
  const [searchTerm, setSearchTerm] = useState('');

  const {
    data: catalogue,
    isLoading: catalogueLoading,
    error: catalogueError,
  } = useQuery({
    queryKey: ['voices', 'catalogue'],
    queryFn: () => voicesApi.getCatalogue(),
    enabled: activeTab === 'catalogue',
  });

  const {
    data: reviewQueue,
    isLoading: queueLoading,
    error: queueError,
  } = useQuery({
    queryKey: ['voices', 'review-queue', offset],
    queryFn: () => voicesApi.getReviewQueue({ limit: PAGE_SIZE, offset }),
    enabled: activeTab === 'review',
  });

  const { data: backfillStatus } = useQuery({
    queryKey: ['voices', 'backfill'],
    queryFn: voicesApi.getBackfillStatus,
    refetchInterval: 5000,
  });

  const invalidateAll = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: ['voices'] });
  }, [queryClient]);

  // Refresh once on completion, including runs that finish between polls.
  const backfillProgressKey = backfillStatus
    ? `${backfillStatus.running}:${backfillStatus.done}:${backfillStatus.failed}:${backfillStatus.total ?? ''}`
    : null;
  const lastBackfillProgressKey = useRef<string | null>(null);
  useEffect(() => {
    if (backfillProgressKey === null) return;
    const previous = lastBackfillProgressKey.current;
    lastBackfillProgressKey.current = backfillProgressKey;
    if (!backfillStatus?.running && previous !== null && previous !== backfillProgressKey) {
      void queryClient.invalidateQueries({ queryKey: ['voices', 'catalogue'] });
      void queryClient.invalidateQueries({ queryKey: ['voices', 'review-queue'] });
    }
  }, [backfillProgressKey, backfillStatus?.running, queryClient]);

  const assignMutation = useMutation({
    mutationFn: voicesApi.assignIdentity,
    onSuccess: (res) => {
      player.stopClip();
      const autoCount = res.match_summary?.auto ?? 0;
      toast.success(
        `Assigned ${res.identity_name} (${res.updated} verified${autoCount > 0 ? `, ${autoCount} auto-matched` : ''})`
      );
      invalidateAll();
    },
    onError: () => toast.error('Failed to assign speaker identity'),
  });

  const rejectMutation = useMutation({
    mutationFn: voicesApi.rejectSuggestion,
    onSuccess: () => {
      player.stopClip();
      toast.success('Suggestion rejected');
      invalidateAll();
    },
    onError: () => toast.error('Failed to reject suggestion'),
  });

  const matchMutation = useMutation({
    mutationFn: (all: boolean) => voicesApi.runMatch(all),
    onSuccess: (res) => {
      toast.success(
        `Matched ${res.matched} voiceprints (${res.auto} auto, ${res.review} review, ${res.unknown} unknown)`
      );
      invalidateAll();
    },
    onError: () => toast.error('Failed to run voiceprint matching'),
  });

  const backfillMutation = useMutation({
    mutationFn: voicesApi.startBackfill,
    onSuccess: () => {
      toast.success('Voiceprint backfill queued');
      void queryClient.invalidateQueries({ queryKey: ['voices', 'backfill'] });
    },
    onError: () => toast.error('Could not start voiceprint backfill'),
  });

  const renameMutation = useMutation({
    mutationFn: ({ identityId, name }: { identityId: number; name: string }) =>
      voicesApi.renameIdentity(identityId, name),
    onSuccess: (res) => {
      toast.success(`Renamed identity to ${res.name}`);
      invalidateAll();
    },
    onError: () => toast.error('Failed to rename identity'),
  });

  const mergeMutation = useMutation({
    mutationFn: voicesApi.mergeIdentities,
    onSuccess: (res) => {
      toast.success(`Merged identities (${res.reassigned} voiceprints reassigned)`);
      invalidateAll();
    },
    onError: () => toast.error('Failed to merge identities'),
  });

  const anyBusy =
    assignMutation.isPending ||
    rejectMutation.isPending ||
    matchMutation.isPending ||
    backfillMutation.isPending ||
    renameMutation.isPending ||
    mergeMutation.isPending;

  const filteredIdentities = useMemo(() => {
    const list = catalogue?.identities ?? [];
    const feedNum = selectedFeedId ? Number(selectedFeedId) : null;
    const q = searchTerm.trim().toLowerCase();

    return list
      .map((identity) => {
        const filteredApps = identity.appearances.filter((app) => {
          if (feedNum !== null && app.feed_id !== feedNum) return false;
          if (!q) return true;
          return (
            identity.name.toLowerCase().includes(q) ||
            app.feed_title.toLowerCase().includes(q) ||
            app.post_title.toLowerCase().includes(q) ||
            app.speaker_label.toLowerCase().includes(q)
          );
        });
        if (feedNum !== null && filteredApps.length === 0) return null;
        if (q && !identity.name.toLowerCase().includes(q) && filteredApps.length === 0) {
          return null;
        }
        return {
          ...identity,
          appearances: filteredApps,
          appearance_count: filteredApps.length,
          feed_count: new Set(filteredApps.map((a) => a.feed_id)).size,
          total_talk_seconds: filteredApps.reduce((acc, a) => acc + a.talk_seconds, 0),
        };
      })
      .filter((entry): entry is VoiceIdentityEntry => entry !== null);
  }, [catalogue?.identities, selectedFeedId, searchTerm]);

  const appearancesByFeed = useMemo(() => {
    const groups = new Map<
      number,
      { feedId: number; feedTitle: string; rows: Array<VoiceAppearance & { identity_name: string }> }
    >();
    for (const identity of filteredIdentities) {
      for (const app of identity.appearances) {
        let entry = groups.get(app.feed_id);
        if (!entry) {
          entry = { feedId: app.feed_id, feedTitle: app.feed_title, rows: [] };
          groups.set(app.feed_id, entry);
        }
        entry.rows.push({ ...app, identity_name: identity.name });
      }
    }
    return Array.from(groups.values()).sort((a, b) =>
      a.feedTitle.localeCompare(b.feedTitle)
    );
  }, [filteredIdentities]);

  const summary = activeTab === 'catalogue'
    ? catalogue?.summary ?? reviewQueue?.summary
    : reviewQueue?.summary ?? catalogue?.summary;
  const queueCount = (summary?.review_count ?? 0) + (summary?.unknown_group_count ?? 0);

  const identities = reviewQueue?.identities ?? catalogue?.identities ?? [];

  return (
    <div className="mx-auto max-w-6xl space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold text-gray-900">Voices</h1>
          <p className="text-sm text-gray-600">
            Catalogue speaker identities across shows and resolve review/unknown voiceprints.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            disabled={anyBusy || backfillStatus?.running}
            onClick={() => backfillMutation.mutate()}
            className="btn btn-secondary btn-sm"
          >
            {backfillStatus?.running ? 'Backfill running' : 'Backfill missing voices'}
          </button>
          <button
            type="button"
            disabled={anyBusy}
            onClick={() => matchMutation.mutate(false)}
            className="btn btn-secondary btn-sm"
          >
            Re-run matching
          </button>
        </div>
      </div>

      {backfillStatus && (backfillStatus.running || backfillStatus.total !== undefined) && (
        <p className="text-sm text-gray-600" role="status">
          Backfill: {backfillStatus.done}/{backfillStatus.total ?? 0} done,{' '}
          {Object.entries(backfillStatus.skipped).map(([reason, count]) => `${reason}: ${count}`).join(', ') || '0 skipped'}, {' '}
          {backfillStatus.failed} failed
          {backfillStatus.current_post ? ` · post ${backfillStatus.current_post}` : ''}
        </p>
      )}

      {summary && (
        <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
          <div className="rounded-lg border border-gray-200 bg-surface px-4 py-3">
            <div className="text-xs text-gray-500">Known voices</div>
            <div className="mt-1 text-lg font-semibold tabular-nums text-gray-900">
              {summary.identity_count}
            </div>
          </div>
          <div className="rounded-lg border border-gray-200 bg-surface px-4 py-3">
            <div className="text-xs text-gray-500">Review suggestions</div>
            <div className="mt-1 text-lg font-semibold tabular-nums text-gray-900">
              {summary.review_count}
            </div>
          </div>
          <div className="rounded-lg border border-gray-200 bg-surface px-4 py-3">
            <div className="text-xs text-gray-500">Unknown voice groups</div>
            <div className="mt-1 text-lg font-semibold tabular-nums text-gray-900">
              {summary.unknown_group_count}
            </div>
          </div>
          <div className="rounded-lg border border-gray-200 bg-surface px-4 py-3">
            <div className="text-xs text-gray-500">Unmatched voiceprints</div>
            <div className="mt-1 text-lg font-semibold tabular-nums text-gray-900">
              {summary.unknown_voiceprint_count}
            </div>
          </div>
        </div>
      )}

      <div className="flex items-center gap-2 border-b border-gray-200">
        <button
          type="button"
          onClick={() => setActiveTab('review')}
          className={`border-b-2 px-3 py-2 text-sm font-medium transition-colors ${
            activeTab === 'review'
              ? 'border-blue-600 text-blue-600'
              : 'border-transparent text-gray-600 hover:text-gray-900'
          }`}
        >
          Review Queue{queueCount > 0 ? ` (${queueCount})` : ''}
        </button>
        <button
          type="button"
          onClick={() => setActiveTab('catalogue')}
          className={`border-b-2 px-3 py-2 text-sm font-medium transition-colors ${
            activeTab === 'catalogue'
              ? 'border-blue-600 text-blue-600'
              : 'border-transparent text-gray-600 hover:text-gray-900'
          }`}
        >
          Catalogue
          {summary ? ` (${summary.identity_count})` : ''}
        </button>
      </div>

      {activeTab === 'review' && (
        <div ref={queueTop} className="space-y-6">
          {queueLoading && (
            <div className="rounded-lg border border-gray-200 bg-surface p-6 text-center text-sm text-gray-500">
              Loading review queue…
            </div>
          )}
          {queueError && (
            <div className="rounded-lg border border-red-200 bg-red-50 p-4 text-sm text-red-700">
              Failed to load voice review queue.
            </div>
          )}

          {reviewQueue &&
            offset === 0 &&
            reviewQueue.review_cards.length === 0 &&
            reviewQueue.unknown_groups.length === 0 && (
              <div className="rounded-lg border border-gray-200 bg-surface p-6 text-center text-sm text-gray-600">
                No voiceprints need review right now.
              </div>
            )}

          {reviewQueue && reviewQueue.review_cards.length > 0 && (
            <section className="space-y-3">
              <h2 className="text-sm font-semibold uppercase tracking-wide text-gray-600">
                Review suggestions ({reviewQueue.summary.review_count})
              </h2>
              <div className="space-y-3">
                {reviewQueue.review_cards.map((card) => (
                  <ReviewVoiceCard
                    key={card.card_id}
                    card={card}
                    identities={identities}
                    player={player}
                    busy={anyBusy}
                    onAssign={(ids, name) =>
                      assignMutation.mutate({ voiceprint_ids: ids, name })
                    }
                    onReject={(ids) =>
                      rejectMutation.mutate({ voiceprint_ids: ids })
                    }
                  />
                ))}
              </div>
            </section>
          )}

          {reviewQueue && reviewQueue.unknown_groups.length > 0 && (
            <section className="space-y-3">
              <h2 className="text-sm font-semibold uppercase tracking-wide text-gray-600">
                Unknown voices ({reviewQueue.summary.unknown_group_count})
              </h2>
              <div className="space-y-3">
                {reviewQueue.unknown_groups.map((card) => (
                  <UnknownGroupCard
                    // Membership in the key: a group that gains voices during
                    // review becomes a fresh card instead of keeping the typed name.
                    key={card.voiceprint_ids.join('-')}
                    card={card}
                    identities={identities}
                    player={player}
                    busy={anyBusy}
                    onAssign={(ids, name) =>
                      assignMutation.mutate({ voiceprint_ids: ids, name })
                    }
                  />
                ))}
              </div>
            </section>
          )}
          {(offset > 0 || queueCount > PAGE_SIZE) && (
            <nav aria-label="Review queue pages" className="flex items-center justify-between text-sm">
              <button
                type="button"
                className="text-blue-600 disabled:text-gray-400"
                disabled={!offset}
                onClick={() => changePage(Math.max(0, offset - PAGE_SIZE))}
              >
                Previous
              </button>
              {reviewQueue && (offset >= queueCount
                ? 'No more voices on this page'
                : `${offset + 1}–${Math.min(offset + PAGE_SIZE, queueCount)} of ${queueCount}`)}
              <button
                type="button"
                className="text-blue-600 disabled:text-gray-400"
                disabled={!reviewQueue || offset + PAGE_SIZE >= queueCount}
                onClick={() => changePage(offset + PAGE_SIZE)}
              >
                Next
              </button>
            </nav>
          )}
        </div>
      )}

      {activeTab === 'catalogue' && (
        <div className="space-y-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="inline-flex rounded-md border border-gray-200 bg-surface p-0.5">
              <button
                type="button"
                onClick={() => setCatalogueView('identity')}
                className={`rounded px-3 py-1 text-xs font-medium ${
                  catalogueView === 'identity'
                    ? 'bg-gray-100 text-gray-900'
                    : 'text-gray-600 hover:text-gray-900'
                }`}
              >
                By Identity
              </button>
              <button
                type="button"
                onClick={() => setCatalogueView('feed')}
                className={`rounded px-3 py-1 text-xs font-medium ${
                  catalogueView === 'feed'
                    ? 'bg-gray-100 text-gray-900'
                    : 'text-gray-600 hover:text-gray-900'
                }`}
              >
                By Show
              </button>
            </div>

            <div className="flex flex-wrap items-center gap-2">
              <select
                value={selectedFeedId}
                onChange={(e) => setSelectedFeedId(e.target.value)}
                className="input text-sm"
                aria-label="Filter by show"
              >
                <option value="">All shows</option>
                {(catalogue?.feeds ?? []).map((feed) => (
                  <option key={feed.id} value={feed.id}>
                    {feed.title} ({pluralize(feed.voice_count, 'voice')})
                  </option>
                ))}
              </select>
              <input
                type="search"
                value={searchTerm}
                onChange={(e) => setSearchTerm(e.target.value)}
                placeholder="Search voices or episodes…"
                className="input text-sm"
              />
            </div>
          </div>

          {catalogueLoading && (
            <div className="rounded-lg border border-gray-200 bg-surface p-6 text-center text-sm text-gray-500">
              Loading speaker catalogue…
            </div>
          )}
          {catalogueError && (
            <div className="rounded-lg border border-red-200 bg-red-50 p-4 text-sm text-red-700">
              Failed to load speaker catalogue.
            </div>
          )}

          {!catalogueLoading &&
            catalogueView === 'identity' &&
            (filteredIdentities.length === 0 ? (
              <div className="rounded-lg border border-gray-200 bg-surface p-6 text-center text-sm text-gray-600">
                No speaker identities match the current filter.
              </div>
            ) : (
              <div className="space-y-4">
                {filteredIdentities.map((identity) => (
                  <IdentityCatalogueCard
                    key={identity.id}
                    identity={identity}
                    allIdentities={catalogue?.identities ?? []}
                    busy={anyBusy}
                    player={player}
                    onReject={(ids) => rejectMutation.mutate({ voiceprint_ids: ids })}
                    onRename={(identityId, name) =>
                      renameMutation.mutate({ identityId, name })
                    }
                    onMerge={(sourceId, targetId) =>
                      mergeMutation.mutate({
                        source_identity_id: sourceId,
                        target_identity_id: targetId,
                      })
                    }
                  />
                ))}
              </div>
            ))}

          {!catalogueLoading &&
            catalogueView === 'feed' &&
            (appearancesByFeed.length === 0 ? (
              <div className="rounded-lg border border-gray-200 bg-surface p-6 text-center text-sm text-gray-600">
                No appearances match the current filter.
              </div>
            ) : (
              <div className="space-y-4">
                {appearancesByFeed.map((group) => (
                  <div
                    key={group.feedId}
                    className="rounded-lg border border-gray-200 bg-surface overflow-hidden"
                  >
                    <div className="border-b border-gray-200 px-4 py-3">
                      <h3 className="text-base font-semibold text-gray-900">
                        {group.feedTitle}
                      </h3>
                      <p className="text-xs text-gray-500">
                        {pluralize(
                          new Set(group.rows.map((r) => r.identity_name)).size,
                          'voice'
                        )}{' '}
                        · {pluralize(group.rows.length, 'appearance')}
                      </p>
                    </div>
                    <AppearanceRows
                      rows={group.rows}
                      lead="identity"
                      check={{
                        player,
                        busy: anyBusy,
                        onReject: (ids) => rejectMutation.mutate({ voiceprint_ids: ids }),
                      }}
                    />
                  </div>
                ))}
              </div>
            ))}
        </div>
      )}
    </div>
  );
}
