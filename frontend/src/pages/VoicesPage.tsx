import { useCallback, useEffect, useId, useMemo, useRef, useState, type ReactNode } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { toast } from 'react-hot-toast';
import { Link } from 'react-router-dom';
import { episodeLink } from '../utils/episodeLink';
import NameAssignForm from '../components/NameAssignForm';
import { PauseIcon, PlayIcon } from '../components/icons';
import { useClipPlayer, type ClipPlayerState } from '../hooks/useClipPlayer';
import {
  feedsApi,
  samePostConflicts,
  voicesApi,
  type UnmatchedEpisode,
  type SamePostConflict,
  type SuggestionSort,
  type VoiceAppearance,
  type VoiceClip,
  type VoiceHeldCard,
  type VoiceIdentityEntry,
  type VoiceQueueSection,
  type VoiceReviewCard,
  type VoiceUnknownGroupCard,
  type VoicesQueueSectionResponse,
} from '../services/api';

type ActionOutcome =
  | { kind: 'ok' }
  | { kind: 'error' }
  | { kind: 'conflict'; conflicts: SamePostConflict[] };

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
    case 'held':
      return 'border-amber-200 bg-amber-50 text-amber-700';
    default:
      return 'border-gray-200 bg-gray-100 text-gray-600';
  }
}

function showNames(items: { feed_title: string }[]): string[] {
  return [...new Set(items.map((item) => item.feed_title).filter(Boolean))];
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
  post_guid: string;
  feed_id: number;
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
  /** Takes the name off a verified or auto row; omitted where rows are read-only. */
  onRemove?: (row: AppearanceRow) => void;
}

// Clips load on first play, so a long list costs nothing until it's used.
function useAppearanceClips(voiceprintId: number, player: ClipPlayerState) {
  const [clips, setClips] = useState<VoiceClip[] | null>(null);
  const [index, setIndex] = useState(0);
  const [loading, setLoading] = useState(false);
  const clipKey = (i: number) => `appearance-${voiceprintId}-${i}`;
  const current = clips !== null && player.activeClipKey === clipKey(index);
  const playing = current && player.isPlaying;

  const play = async (step = 0) => {
    let list = clips;
    if (list === null) {
      const wanted = player.claim();
      setLoading(true);
      try {
        list = (await voicesApi.getVoiceprintClips(voiceprintId)).clips;
        setClips(list);
      } catch {
        if (wanted()) toast.error('Could not load clips for this appearance');
        return;
      } finally {
        setLoading(false);
      }
      if (!wanted()) return;
    }
    if (list.length === 0) {
      toast.error('No playable clip for this speaker');
      return;
    }
    const next = (index + step) % list.length;
    setIndex(next);
    player.playClip(clipKey(next), list[next]);
  };

  return { clips, index, loading, current, playing, play };
}

/**
 * One episode a voice appears in, with its own listen control. The quote and
 * progress unfold under the row once it has been played.
 */
function AppearanceItem({
  row,
  lead,
  check,
  trailing,
  after,
  scoreInMeta = false,
  muted = false,
  compact = false,
}: {
  row: AppearanceRow;
  lead?: string;
  check: RowCheck;
  /** Row actions; replaces the match chip. */
  trailing?: ReactNode;
  /** Folds out under the row, aligned with its text. */
  after?: ReactNode;
  scoreInMeta?: boolean;
  /** Handled rows stay in place, dimmed, so the list doesn't shift. */
  muted?: boolean;
  /** Review rows: drop the date and speaker label, which don't help the decision. */
  compact?: boolean;
}) {
  const clip = useAppearanceClips(row.voiceprint_id, check.player);
  const { clips, index, loading, current, playing, play } = clip;
  const quote = clips && clips.length > 0 ? clips[index] : null;
  const canReject =
    check.onRemove !== undefined &&
    (row.match_status === 'auto' || row.match_status === 'verified');
  const label = playing ? 'Pause' : 'Play';
  const chip = !trailing && row.match_status && row.match_status !== 'unknown' ? (
    <MatchChip status={row.match_status} score={row.match_score} />
  ) : null;

  return (
    <li className="py-3">
      <div
        className={`flex flex-wrap items-start gap-x-3 gap-y-2 sm:flex-nowrap ${muted ? 'opacity-60' : ''}`}
      >
        <button
          type="button"
          onClick={() => void play()}
          disabled={loading}
          aria-busy={loading}
          aria-label={`${label} ${row.speaker_label} in ${row.post_title}`}
          title={label}
          className="touch-target mt-0.5 inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-gray-900 text-surface transition-colors hover:bg-gray-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500 focus-visible:ring-offset-2 disabled:bg-gray-200 disabled:text-gray-600"
        >
          {loading ? (
            <span
              aria-hidden="true"
              className="h-3.5 w-3.5 animate-spin rounded-full border-2 border-current border-t-transparent motion-reduce:animate-none"
            />
          ) : playing ? (
            <PauseIcon className="h-4 w-4" />
          ) : (
            <PlayIcon className="h-4 w-4" />
          )}
        </button>
        <div className="min-w-0 flex-1">
          <p className="line-clamp-2 break-words text-sm font-medium text-gray-900">
            <Link
              to={episodeLink(row.feed_id, row.post_guid)}
              className="hover:text-blue-600 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500/40"
            >
              {row.post_title}
            </Link>
          </p>
          <p className="mt-0.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-gray-500">
            {[
              lead ? <span className="font-medium text-gray-800">{lead}</span> : null,
              compact ? null : formatDate(row.release_date),
              compact ? null : <span className="font-mono">{row.speaker_label}</span>,
              <span className="tabular-nums">{formatSeconds(row.talk_seconds)}</span>,
              scoreInMeta && row.match_score !== null ? (
                <span className="tabular-nums">{row.match_score.toFixed(2)}</span>
              ) : null,
            ]
              .filter(Boolean)
              .map((part, i) => (
                <span key={i} className="whitespace-nowrap">
                  {part}
                </span>
              ))}
            {chip && <span className="sm:hidden">{chip}</span>}
          </p>
        </div>
        {chip && <div className="hidden shrink-0 pt-0.5 sm:block">{chip}</div>}
        {trailing && (
          <div className="flex basis-full flex-wrap items-center gap-1 pl-11 sm:basis-auto sm:shrink-0 sm:flex-nowrap sm:pl-0">
            {trailing}
          </div>
        )}
      </div>

      {(quote || canReject) && (
        <div className="mt-2 space-y-2 sm:pl-11">
          {quote && current && (
            <div className="h-1 w-full overflow-hidden rounded-full bg-gray-200">
              <div
                className="h-full bg-blue-600 transition-[width] duration-150 motion-reduce:transition-none"
                style={{ width: `${Math.round(check.player.progress * 100)}%` }}
              />
            </div>
          )}
          {quote && (
            <p className="break-words text-sm leading-relaxed text-gray-700">“{quote.text}”</p>
          )}
          <div className="-ml-2.5 flex flex-wrap items-center gap-2">
            {clips && clips.length > 1 && (
              <button
                type="button"
                onClick={() => void play(1)}
                className="btn btn-ghost btn-sm"
              >
                Next clip
                <span className="tabular-nums text-gray-500">
                  {index + 1}/{clips.length}
                </span>
              </button>
            )}
            {canReject && (
              <button
                type="button"
                disabled={check.busy}
                onClick={() => {
                  check.player.stopClip();
                  check.onRemove?.(row);
                }}
                className="btn btn-ghost btn-sm"
              >
                Not this person
              </button>
            )}
          </div>
        </div>
      )}
      {after && <div className="mt-2 space-y-2 sm:pl-11">{after}</div>}
    </li>
  );
}

function AppearanceList({
  rows,
  check,
  leadFor,
  initial,
  noun = 'episode',
  inset = false,
}: {
  rows: AppearanceRow[];
  check: RowCheck;
  leadFor?: (row: AppearanceRow) => string | undefined;
  initial: number;
  noun?: string;
  inset?: boolean;
}) {
  const [expanded, setExpanded] = useState(false);
  const visible = expanded ? rows : rows.slice(0, initial);
  return (
    <div>
      <ul className={`divide-y divide-gray-200 ${inset ? 'px-4' : 'border-y border-gray-200'}`}>
        {visible.map((row) => (
          <AppearanceItem key={row.voiceprint_id} row={row} lead={leadFor?.(row)} check={check} />
        ))}
      </ul>
      {rows.length > initial && (
        <button
          type="button"
          aria-expanded={expanded}
          onClick={() => setExpanded(!expanded)}
          className={`btn btn-ghost btn-sm mt-2 ${inset ? 'mx-1.5 mb-2' : '-ml-2.5'}`}
        >
          {expanded ? 'Show fewer' : `Show all ${rows.length} ${noun}s`}
        </button>
      )}
    </div>
  );
}

type AssignHandler = (
  voiceprintIds: number[],
  name: string,
  allowSamePostIds?: number[]
) => Promise<ActionOutcome>;

/**
 * One name given to one episode's two voices needs the admin's say-so: lists
 * each such episode with playable rows and lets them confirm it per episode.
 */
function SamePostConflictPanel({
  name,
  conflicts,
  player,
  busy,
  onRetry,
  onLeaveOut,
  onCancel,
}: {
  name: string;
  conflicts: SamePostConflict[];
  player: ClipPlayerState;
  busy: boolean;
  onRetry: (allowPostIds: number[]) => void;
  onLeaveOut?: () => void;
  onCancel: () => void;
}) {
  const headingId = useId();
  const [allowed, setAllowed] = useState<Set<number>>(new Set());
  const toggle = (postId: number) =>
    setAllowed((prev) => {
      const next = new Set(prev);
      if (next.has(postId)) next.delete(postId);
      else next.add(postId);
      return next;
    });

  return (
    <section
      aria-labelledby={headingId}
      className="space-y-3 rounded-lg border border-amber-200 bg-amber-50 p-3"
    >
      <p id={headingId} className="text-sm font-medium text-amber-900">
        {name} would have more than one voice in these episodes.
      </p>
      {conflicts.map((conflict) => (
        <div key={conflict.post_id} className="rounded-md border border-amber-200 bg-surface">
          <div className="px-3 pt-2">
            <p className="break-words text-sm font-medium text-gray-900">
              {conflict.voiceprints.length > 0 ? (
                <Link
                  to={episodeLink(conflict.voiceprints[0].feed_id, conflict.voiceprints[0].post_guid)}
                  className="hover:text-blue-600 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500/40"
                >
                  {conflict.post_title}
                </Link>
              ) : (
                conflict.post_title
              )}
            </p>
            <p className="text-xs text-gray-500">
              {conflict.feed_title} · {formatDate(conflict.release_date)}
            </p>
          </div>
          <ul className="divide-y divide-gray-200 px-3">
            {conflict.voiceprints.map((vp) => (
              <AppearanceItem
                key={vp.voiceprint_id}
                row={{ ...vp, identity_name: vp.identity_name ?? undefined }}
                lead={vp.requested ? 'This voice' : (vp.identity_name ?? undefined)}
                check={{ player, busy }}
              />
            ))}
          </ul>
          <label className="flex min-h-11 cursor-pointer items-center gap-2 border-t border-gray-200 px-3 text-sm text-gray-800">
            <input
              type="checkbox"
              className="h-4 w-4"
              checked={allowed.has(conflict.post_id)}
              onChange={() => toggle(conflict.post_id)}
            />
            Same person
          </label>
        </div>
      ))}
      <div className="flex flex-wrap items-center gap-2">
        <button
          type="button"
          disabled={busy || allowed.size === 0}
          onClick={() => onRetry([...allowed])}
          className="btn btn-primary btn-sm min-h-11 sm:min-h-0"
        >
          Assign anyway ({allowed.size})
        </button>
        {onLeaveOut && (
          <button
            type="button"
            disabled={busy}
            onClick={onLeaveOut}
            className="btn btn-secondary btn-sm min-h-11 sm:min-h-0"
          >
            Skip these episodes
          </button>
        )}
        <button
          type="button"
          onClick={onCancel}
          className="btn btn-ghost btn-sm min-h-11 sm:min-h-0"
        >
          Cancel
        </button>
      </div>
    </section>
  );
}

function useAssignFlow(
  onAssign: AssignHandler,
  player: ClipPlayerState,
  busy: boolean,
  onDone?: (ids: number[], name: string) => void
) {
  const [pending, setPending] = useState<{
    ids: number[];
    name: string;
    conflicts: SamePostConflict[];
    approved: number[];
  } | null>(null);

  const isPending = (action: typeof pending, ids: number[], name: string) =>
    action !== null && action.name === name && action.ids.join() === ids.join();

  // Each request must carry every approval so far: the server checks all
  // episodes again and knows nothing of earlier attempts.
  const run = async (ids: number[], name: string, approved: number[]) => {
    const outcome = await onAssign(ids, name, approved);
    if (outcome.kind === 'error') {
      setPending((prev) => (prev && isPending(prev, ids, name) ? { ...prev, approved } : prev));
      return false;
    }
    if (outcome.kind === 'ok') onDone?.(ids, name);
    setPending(
      outcome.kind === 'conflict' ? { ids, name, conflicts: outcome.conflicts, approved } : null
    );
    return outcome.kind === 'ok';
  };

  const assign = (ids: number[], name: string) =>
    run(ids, name, pending && isPending(pending, ids, name) ? pending.approved : []);

  const leaveOut = () => {
    if (!pending) return;
    const skipped = new Set(
      pending.conflicts.flatMap((c) =>
        c.voiceprints.filter((vp) => vp.requested).map((vp) => vp.voiceprint_id)
      )
    );
    const remaining = pending.ids.filter((id) => !skipped.has(id));
    if (remaining.length === 0) {
      setPending(null);
      toast('Nothing left to assign');
      return;
    }
    void run(remaining, pending.name, pending.approved);
  };

  const panel = pending ? (
    <SamePostConflictPanel
      key={pending.conflicts.map((c) => c.post_id).join('-')}
      name={pending.name}
      conflicts={pending.conflicts}
      player={player}
      busy={busy}
      onRetry={(allow) =>
        void run(pending.ids, pending.name, [...new Set([...pending.approved, ...allow])])
      }
      onLeaveOut={leaveOut}
      onCancel={() => setPending(null)}
    />
  ) : null;

  return { assign, panel };
}

type Resolve = (cardIds: string[], label: string) => void;

function SuggestionRow({
  card,
  identities,
  player,
  busy,
  assign,
  onReject,
  resolved,
  showName = false,
}: {
  card: VoiceReviewCard;
  identities: { id: number; name: string }[];
  player: ClipPlayerState;
  busy: boolean;
  assign: (ids: number[], name: string) => Promise<boolean>;
  onReject: (card: VoiceReviewCard) => void;
  resolved: string | undefined;
  showName?: boolean;
}) {
  // Naming someone else is rare; it opens only after "Not them".
  const [rejected, setRejected] = useState(false);
  const [naming, setNaming] = useState(false);
  const appearance = card.appearances[0];
  if (!appearance) return null;
  const name = card.suggested_identity_name;
  const canName = rejected && resolved !== undefined && !resolved.startsWith('Named ');
  return (
    <AppearanceItem
      row={{ ...appearance, match_score: card.match_score }}
      lead={showName ? (name ?? undefined) : undefined}
      check={{ player, busy }}
      scoreInMeta
      compact
      muted={resolved !== undefined}
      trailing={
        resolved !== undefined ? (
          <>
            <span className="inline-flex min-h-[30px] items-center text-sm text-gray-600">
              {resolved}
            </span>
            {canName && (
              <button
                type="button"
                aria-expanded={naming}
                onClick={() => setNaming((v) => !v)}
                className="btn btn-ghost btn-sm"
              >
                Name it
              </button>
            )}
          </>
        ) : (
          <>
            {name && (
              <button
                type="button"
                disabled={busy}
                onClick={() => void assign(card.voiceprint_ids, name)}
                aria-label={`Confirm ${name} in ${appearance.post_title}`}
                className="btn btn-secondary btn-sm"
              >
                Confirm
              </button>
            )}
            <button
              type="button"
              disabled={busy}
              onClick={() => {
                setRejected(true);
                onReject(card);
              }}
              className="btn btn-ghost btn-sm"
            >
              Not them
            </button>
          </>
        )
      }
      after={
        naming && canName ? (
          <NameAssignForm
            identities={identities}
            voiceprintIds={card.voiceprint_ids}
            busy={busy}
            placeholder="Name"
            submitLabel="Assign"
            submitClassName="btn btn-secondary btn-sm"
            onAssign={async (ids, assigned) => {
              const ok = await assign(ids, assigned);
              if (ok) setNaming(false);
              return ok;
            }}
          />
        ) : null
      }
    />
  );
}

/** Every suggestion for one person, so they can be confirmed together. */
function SuggestionGroup({
  name,
  cards,
  identities,
  player,
  busy,
  onAssign,
  onReject,
  resolved,
  onResolve,
}: {
  name: string | null;
  cards: VoiceReviewCard[];
  identities: { id: number; name: string }[];
  player: ClipPlayerState;
  busy: boolean;
  onAssign: AssignHandler;
  onReject: (ids: number[]) => Promise<boolean>;
  resolved: Map<string, string>;
  onResolve: Resolve;
}) {
  const { assign, panel } = useAssignFlow(onAssign, player, busy, (ids, assigned) => {
    const done = new Set(ids);
    onResolve(
      cards.filter((card) => card.voiceprint_ids.every((id) => done.has(id))).map((card) => card.card_id),
      `Confirmed as ${assigned}`
    );
  });
  const open = cards.filter((card) => !resolved.has(card.card_id));
  const shows = showNames(cards.flatMap((card) => card.appearances));
  const reject = async (card: VoiceReviewCard) => {
    if (await onReject(card.voiceprint_ids)) {
      onResolve([card.card_id], `Not ${card.suggested_identity_name ?? 'them'}`);
    }
  };
  return (
    <div className="rounded-lg border border-gray-200 bg-surface">
      {/* Sticks while scrolling the block, so the name stays next to the rows. */}
      <div className="sticky -top-4 z-10 flex flex-wrap items-center justify-between gap-2 rounded-t-lg border-b border-gray-200 bg-surface px-4 py-3">
        <div className="min-w-0">
          <h3 className="text-sm font-semibold text-gray-900">{name ?? 'One episode each'}</h3>
          <p className="text-xs text-gray-500">
            {pluralize(cards.length, 'episode')}
            {shows.length > 0 && <> · {shows.join(', ')}</>}
          </p>
        </div>
        {name && open.length > 1 && (
          <button
            type="button"
            disabled={busy}
            onClick={() => void assign(open.flatMap((card) => card.voiceprint_ids), name)}
            className="btn btn-primary btn-sm"
          >
            Confirm all ({open.length})
          </button>
        )}
      </div>
      <ul className="divide-y divide-gray-200 px-4">
        {cards.map((card) => (
          <SuggestionRow
            key={card.card_id}
            card={card}
            identities={identities}
            player={player}
            busy={busy}
            assign={assign}
            onReject={(c) => void reject(c)}
            resolved={resolved.get(card.card_id)}
            showName={name === null}
          />
        ))}
      </ul>
      {panel && <div className="px-4 pb-4">{panel}</div>}
    </div>
  );
}

function groupSuggestions(cards: VoiceReviewCard[]) {
  // Cards arrive in the chosen sort order; each block sits where its first card does.
  const rank = new Map(cards.map((card, i) => [card.card_id, i]));
  const groups = new Map<string, { name: string | null; cards: VoiceReviewCard[] }>();
  for (const card of cards) {
    const key = card.suggested_identity_name ?? '';
    const group = groups.get(key) ?? { name: card.suggested_identity_name, cards: [] };
    group.cards.push(card);
    groups.set(key, group);
  }
  // A one-row box per person is mostly chrome; one-episode people share a block.
  const all = [...groups.values()];
  const multi = all.filter((group) => group.cards.length > 1);
  const singles = all.filter((group) => group.cards.length === 1).flatMap((group) => group.cards);
  const blocks = singles.length > 1 ? [...multi, { name: null, cards: singles }] : all;
  const first = (group: { cards: VoiceReviewCard[] }) => rank.get(group.cards[0].card_id) ?? 0;
  return blocks.sort((a, b) => first(a) - first(b));
}

/** A held voice or an unknown voice: one row, with naming folded away. */
function NameableRow({
  card,
  identities,
  player,
  busy,
  onAssign,
  resolved,
  onResolve,
}: {
  card: VoiceHeldCard | VoiceUnknownGroupCard;
  identities: { id: number; name: string }[];
  player: ClipPlayerState;
  busy: boolean;
  onAssign: AssignHandler;
  resolved: string | undefined;
  onResolve: Resolve;
}) {
  const [open, setOpen] = useState(false);
  const { assign, panel } = useAssignFlow(onAssign, player, busy, (_ids, name) => {
    setOpen(false);
    onResolve([card.card_id], `Named ${name}`);
  });
  const rows = useMemo(
    () => [...card.appearances].sort((a, b) => b.talk_seconds - a.talk_seconds),
    [card.appearances]
  );
  const top = rows[0];
  if (!top) return null;
  const episodes = card.kind === 'unknown_group' ? card.episode_count : rows.length;
  // Total across episodes: that's what decides whether a voice is worth naming.
  const totalTalk = rows.reduce((sum, row) => sum + row.talk_seconds, 0);
  return (
    <AppearanceItem
      row={{ ...top, talk_seconds: totalTalk, match_status: null, match_score: null }}
      lead={episodes > 1 ? pluralize(episodes, 'episode') : top.feed_title}
      check={{ player, busy }}
      compact
      muted={resolved !== undefined}
      trailing={
        resolved !== undefined ? (
          <span className="inline-flex min-h-[30px] items-center text-sm text-gray-600">{resolved}</span>
        ) : (
          <button
            type="button"
            aria-expanded={open}
            onClick={() => setOpen((v) => !v)}
            className="btn btn-secondary btn-sm"
          >
            Name
          </button>
        )
      }
      after={
        open && resolved === undefined ? (
          <>
            {rows.length > 1 && (
              <AppearanceList rows={rows.slice(1)} check={{ player, busy }} initial={4} />
            )}
            {panel}
            <NameAssignForm
              identities={identities}
              voiceprintIds={card.voiceprint_ids}
              busy={busy}
              placeholder="Name"
              submitLabel="Assign"
              submitClassName="btn btn-primary btn-sm"
              onAssign={assign}
            />
          </>
        ) : null
      }
    />
  );
}

function IdentityCatalogueCard({
  identity,
  allIdentities,
  busy,
  player,
  onRemove,
  onRename,
  onMerge,
}: {
  identity: VoiceIdentityEntry;
  allIdentities: VoiceIdentityEntry[];
  busy: boolean;
  player: ClipPlayerState;
  onRemove: (row: AppearanceRow, name: string) => void;
  onRename: (identityId: number, newName: string) => void;
  onMerge: (
    sourceId: number,
    targetId: number,
    allowSamePostIds?: number[]
  ) => Promise<ActionOutcome>;
}) {
  const [renaming, setRenaming] = useState(false);
  const [renameValue, setRenameValue] = useState(identity.name);
  const [merging, setMerging] = useState(false);
  const [mergeTargetId, setMergeTargetId] = useState('');
  const [mergeConflicts, setMergeConflicts] = useState<SamePostConflict[] | null>(null);
  const [mergeApproved, setMergeApproved] = useState<number[]>([]);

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

  const resetMergeConflicts = () => {
    setMergeConflicts(null);
    setMergeApproved([]);
  };

  const runMerge = async (allow: number[] = []) => {
    const targetId = Number(mergeTargetId);
    if (!Number.isFinite(targetId) || targetId <= 0) return;
    const approved = [...new Set([...mergeApproved, ...allow])];
    setMergeApproved(approved);
    const outcome = await onMerge(identity.id, targetId, approved);
    if (outcome.kind === 'conflict') {
      setMergeConflicts(outcome.conflicts);
      return;
    }
    if (outcome.kind === 'ok') {
      resetMergeConflicts();
      setMerging(false);
      setMergeTargetId('');
    }
  };

  const handleMergeSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    void runMerge();
  };

  const mergeTargetName = otherIdentities.find((o) => String(o.id) === mergeTargetId)?.name;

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
            onChange={(e) => {
              setMergeTargetId(e.target.value);
              resetMergeConflicts();
            }}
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
            onClick={() => {
              setMerging(false);
              resetMergeConflicts();
            }}
            className="btn btn-secondary btn-sm"
          >
            Cancel
          </button>
        </form>
      )}

      {merging && mergeConflicts && (
        <div className="border-b border-gray-200 bg-gray-50 px-4 py-2.5">
          <SamePostConflictPanel
            key={mergeConflicts.map((c) => c.post_id).join('-')}
            name={mergeTargetName ?? 'this person'}
            conflicts={mergeConflicts}
            player={player}
            busy={busy}
            onRetry={(allow) => void runMerge(allow)}
            onCancel={resetMergeConflicts}
          />
        </div>
      )}

      {identity.appearances.length === 0 ? (
        <div className="px-4 py-3 text-xs text-gray-500">
          No verified or auto-matched appearances yet.
        </div>
      ) : (
        <AppearanceList
          rows={identity.appearances}
          check={{ player, busy, onRemove: (row) => onRemove(row, identity.name) }}
          leadFor={(row) => row.feed_title}
          initial={10}
          noun="appearance"
          inset
        />
      )}
    </div>
  );
}

function isSuggestionSection(section: VoiceQueueSection): boolean {
  return section === 'suggestions' || section === 'low_confidence';
}

/** Episodes the backfill couldn't match; a full reprocess records their voices. */
function UnmatchedEpisodes({ episodes }: { episodes: UnmatchedEpisode[] }) {
  const [open, setOpen] = useState(false);
  const [queued, setQueued] = useState<Set<string>>(() => new Set());
  if (episodes.length === 0) return null;
  const reprocess = async (guid: string) => {
    try {
      await feedsApi.reprocessPost(guid);
      setQueued((prev) => new Set(prev).add(guid));
    } catch {
      toast.error('Reprocess failed to start');
    }
  };
  return (
    <div className="text-sm">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className="text-gray-600 underline-offset-2 hover:text-gray-900 hover:underline"
      >
        {pluralize(episodes.length, 'episode')} couldn't be matched
      </button>
      {open && (
        <ul className="mt-2 divide-y divide-gray-200 rounded-lg border border-gray-200 bg-surface px-4">
          {episodes.map((episode) => (
            <li key={episode.post_id} className="flex items-center justify-between gap-3 py-2">
              <div className="min-w-0">
                <p className="truncate text-gray-900">
                  <Link
                    to={episodeLink(episode.feed_id, episode.post_guid)}
                    className="hover:text-blue-600 hover:underline"
                  >
                    {episode.title}
                  </Link>
                </p>
                <p className="text-xs text-gray-500">{episode.feed_title}</p>
              </div>
              {queued.has(episode.post_guid) ? (
                <span className="shrink-0 text-sm text-gray-600">Queued</span>
              ) : (
                <button
                  type="button"
                  onClick={() => void reprocess(episode.post_guid)}
                  className="btn btn-secondary btn-sm shrink-0"
                >
                  Reprocess
                </button>
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

// Suggestion cards carry no clips, and a person's suggestions should not split across pages.
const SUGGESTION_PAGE_SIZE = 100;
const PAGE_SIZE = 20;

type QueueCard = VoicesQueueSectionResponse['cards'][number];

function QueueSection({
  section,
  title,
  count,
  feedId,
  sort,
  collapsible,
  identities,
  player,
  busy,
  onAssign,
  onReject,
}: {
  section: VoiceQueueSection;
  title: string;
  count: number;
  feedId: number | null;
  sort: SuggestionSort;
  collapsible: boolean;
  identities: Array<{ id: number; name: string }>;
  player: ClipPlayerState;
  busy: boolean;
  onAssign: AssignHandler;
  onReject: (ids: number[]) => Promise<boolean>;
}) {
  const [open, setOpen] = useState(!collapsible);
  const [offset, setOffset] = useState(0);
  // Handled cards stay in place until Refresh, so the list doesn't move under you.
  const [resolved, setResolved] = useState<Map<string, string>>(() => new Map());
  const onResolve: Resolve = (cardIds, label) =>
    setResolved((prev) => {
      const next = new Map(prev);
      for (const id of cardIds) next.set(id, label);
      return next;
    });
  const top = useRef<HTMLElement>(null);
  const queryClient = useQueryClient();
  const [advancing, setAdvancing] = useState(false);
  const isSuggestions = isSuggestionSection(section);
  const pageSize = isSuggestions ? SUGGESTION_PAGE_SIZE : PAGE_SIZE;
  const pageKey = ['voices', 'review-queue', section, feedId, offset, sort];
  const fetchPage = (at: number) =>
    voicesApi.getReviewQueueSection({
      section,
      limit: pageSize,
      offset: at,
      ...(isSuggestions ? { sort } : {}),
      ...(feedId !== null ? { feed_id: feedId } : {}),
    });
  const { data, isLoading, error, refetch } = useQuery({
    queryKey: pageKey,
    queryFn: () => fetchPage(offset),
    enabled: open,
    // A background refetch would drop handled cards from under the reader.
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });

  // Every voice shown so far in this sort order, across pages.
  const seen = useRef<{ sort: SuggestionSort; ids: Set<number> }>({ sort, ids: new Set() });
  useEffect(() => {
    if (seen.current.sort !== sort) seen.current = { sort, ids: new Set() };
    for (const card of data?.cards ?? []) {
      for (const id of card.voiceprint_ids) seen.current.ids.add(id);
    }
  }, [data, sort]);

  if (!collapsible && count === 0 && resolved.size === 0) return null;

  function refresh() {
    setResolved(new Map());
    void refetch();
  }

  function changePage(next: number) {
    player.stopClip();
    setResolved(new Map());
    top.current?.scrollIntoView({ block: 'start' });
    setOffset(next);
  }

  // Handled cards may or may not have left the section, and a rematch can take
  // others with them, so the next offset comes from the server's current list.
  async function nextPage() {
    const onPage = new Set(data?.cards.flatMap((card) => card.voiceprint_ids));
    const allIn = (ids: Set<number>) => (card: QueueCard) =>
      card.voiceprint_ids.every((id) => ids.has(id));
    const wasSeen = allIn(seen.current.ids);
    setAdvancing(true);
    try {
      const current = await fetchPage(offset);
      let at = offset;
      let page = current;
      let isPast = allIn(onPage);
      // An unseen first card means unseen ones may have moved before this offset.
      while (at > 0 && !(page.cards.length > 0 && wasSeen(page.cards[0]))) {
        at = Math.max(0, at - pageSize);
        page = await fetchPage(at);
        isPast = wasSeen;
      }
      const first = page.cards.findIndex((card) => !isPast(card));
      const next = at + (first === -1 ? page.cards.length : first);
      const atEnd = next >= page.counts[section];
      if (atEnd || next === offset) queryClient.setQueryData(pageKey, current);
      changePage(atEnd ? offset : next);
    } catch {
      toast.error('Could not load the next page');
    } finally {
      setAdvancing(false);
    }
  }

  // The count when this page loaded: handling cards lowers the live count
  // while the cards after this page are still unseen.
  const total = Math.max(data?.counts[section] ?? 0, count);

  function renderBody(cards: QueueCard[]) {
    if (isSuggestions) {
      const reviewCards = cards.filter((card): card is VoiceReviewCard => card.kind === 'review');
      return (
        <div className="space-y-3">
          {groupSuggestions(reviewCards).map((group) => (
            <SuggestionGroup
              key={group.name ?? '__singles'}
              name={group.name}
              cards={group.cards}
              identities={identities}
              player={player}
              busy={busy || advancing}
              onAssign={onAssign}
              onReject={onReject}
              resolved={resolved}
              onResolve={onResolve}
            />
          ))}
        </div>
      );
    }
    return (
      <ul className="divide-y divide-gray-200 rounded-lg border border-gray-200 bg-surface px-4">
        {cards.map((card) =>
          card.kind === 'review' ? null : (
            <NameableRow
              // Membership in the key: a group that gains voices during
              // review becomes a fresh row instead of keeping the typed name.
              key={card.voiceprint_ids.join('-')}
              card={card}
              identities={identities}
              player={player}
              busy={busy || advancing}
              onAssign={onAssign}
              resolved={resolved.get(card.card_id)}
              onResolve={onResolve}
            />
          )
        )}
      </ul>
    );
  }

  const headingClass = 'text-sm font-semibold uppercase tracking-wide text-gray-600';
  return (
    <section ref={top} className="space-y-3" aria-label={title}>
      {/* Refresh sits in the heading row so showing it never shifts the list. */}
      <div className="flex min-h-[30px] items-center justify-between gap-2">
        {collapsible ? (
          <button
            type="button"
            aria-expanded={open}
            onClick={() => setOpen((v) => !v)}
            className={`${headingClass} flex w-full items-center gap-2 text-left hover:text-gray-900`}
          >
            <span aria-hidden="true">{open ? '▾' : '▸'}</span>
            {title} ({count})
          </button>
        ) : (
          <h2 className={headingClass}>
            {title} ({count})
          </h2>
        )}
        {resolved.size > 0 && (
          <button type="button" onClick={refresh} className="btn btn-ghost btn-sm shrink-0">
            Refresh ({resolved.size} done)
          </button>
        )}
      </div>
      {open && isLoading && <div className="text-sm text-gray-500">Loading…</div>}
      {open && error && (
        <div className="rounded-lg border border-red-200 bg-red-50 p-4 text-sm text-red-700">
          Failed to load {title.toLowerCase()}.
        </div>
      )}
      {open && data && data.cards.length === 0 && offset === 0 && (
        <div className="text-sm text-gray-500">None.</div>
      )}
      {open && data && data.cards.length > 0 && (
        renderBody(data.cards)
      )}
      {open && (offset > 0 || total > pageSize) && (
        <nav aria-label={`${title} pages`} className="flex items-center justify-between text-sm">
          <button
            type="button"
            className="text-blue-600 disabled:text-gray-400"
            disabled={!offset || advancing}
            onClick={() => changePage(Math.max(0, offset - pageSize))}
          >
            Previous
          </button>
          {offset >= total
            ? 'No more voices on this page'
            : `${offset + 1}–${Math.min(offset + pageSize, total)} of ${total}`}
          <button
            type="button"
            className="text-blue-600 disabled:text-gray-400"
            disabled={offset + pageSize >= total || busy || advancing}
            onClick={() => void nextPage()}
          >
            Next
          </button>
        </nav>
      )}
    </section>
  );
}

export default function VoicesPage() {
  const queryClient = useQueryClient();
  const player = useClipPlayer();
  const [queueFeedId, setQueueFeedId] = useState<number | null>(null);
  const [suggestionSort, setSuggestionSort] = useState<SuggestionSort>('score');

  const [activeTab, setActiveTab] = useState<ActiveTab>('review');
  const [catalogueView, setCatalogueView] = useState<CatalogueView>('identity');
  const [selectedFeedId, setSelectedFeedId] = useState<string>('');
  const [searchTerm, setSearchTerm] = useState('');

  // Each of these replaces the list, and its clip controls with it.
  const showCatalogueBy = (view: typeof catalogueView) => {
    if (view !== catalogueView) player.stopClip();
    setCatalogueView(view);
  };

  const selectTab = (tab: ActiveTab) => {
    if (tab !== activeTab) player.stopClip();
    setActiveTab(tab);
  };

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
    queryKey: ['voices', 'review-queue', 'meta', queueFeedId],
    queryFn: () =>
      voicesApi.getReviewQueueSection({
        section: 'suggestions',
        limit: 1,
        ...(queueFeedId !== null ? { feed_id: queueFeedId } : {}),
      }),
    enabled: activeTab === 'review',
  });

  const { data: backfillStatus } = useQuery({
    queryKey: ['voices', 'backfill'],
    queryFn: voicesApi.getBackfillStatus,
    refetchInterval: 5000,
  });

  const invalidateAll = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: ['voices'] });
    // People pages show who is named in which episode.
    for (const key of ['people', 'person', 'person-speech']) {
      void queryClient.invalidateQueries({ queryKey: [key] });
    }
  }, [queryClient]);

  // Review actions refresh counts, the catalogue and People pages, but not the
  // open review lists: those keep handled rows in place until Refresh.
  const invalidateAfterReview = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: ['voices', 'catalogue'] });
    void queryClient.invalidateQueries({ queryKey: ['voices', 'review-queue', 'meta'] });
    for (const key of ['people', 'person', 'person-speech']) {
      void queryClient.invalidateQueries({ queryKey: [key] });
    }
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
      invalidateAfterReview();
    },
    onError: (err) => {
      if (!samePostConflicts(err)) toast.error('Failed to assign speaker identity');
    },
  });

  const assign: AssignHandler = async (ids, name, allow) => {
    try {
      await assignMutation.mutateAsync({
        voiceprint_ids: ids,
        name,
        ...(allow && allow.length > 0 ? { allow_same_post_ids: allow } : {}),
      });
      return { kind: 'ok' };
    } catch (err) {
      const conflicts = samePostConflicts(err);
      return conflicts ? { kind: 'conflict', conflicts } : { kind: 'error' };
    }
  };

  const rejectMutation = useMutation({
    mutationFn: voicesApi.rejectSuggestion,
    onSuccess: () => {
      player.stopClip();
      invalidateAfterReview();
    },
    onError: () => toast.error('Failed to reject suggestion'),
  });

  const reject = async (ids: number[]): Promise<boolean> => {
    try {
      await rejectMutation.mutateAsync({ voiceprint_ids: ids });
      return true;
    } catch {
      return false;
    }
  };

  const holdMutation = useMutation({
    mutationFn: ({ row }: { row: AppearanceRow; name: string }) =>
      voicesApi.holdVoiceprints({ voiceprint_ids: [row.voiceprint_id] }),
    onSuccess: (_res, { row, name }) => {
      player.stopClip();
      toast.success(
        `Removed ${name} from ${row.speaker_label}`
      );
      invalidateAll();
    },
    onError: () => toast.error('Could not remove the name; reload and try again'),
  });

  // Held voices wait for an admin; a rejected one could be matched again.
  const removeName = (row: AppearanceRow, name: string) => holdMutation.mutate({ row, name });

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
    onError: (err) => {
      if (!samePostConflicts(err)) toast.error('Failed to merge identities');
    },
  });

  const merge = async (
    sourceId: number,
    targetId: number,
    allow?: number[]
  ): Promise<ActionOutcome> => {
    try {
      await mergeMutation.mutateAsync({
        source_identity_id: sourceId,
        target_identity_id: targetId,
        ...(allow && allow.length > 0 ? { allow_same_post_ids: allow } : {}),
      });
      return { kind: 'ok' };
    } catch (err) {
      const conflicts = samePostConflicts(err);
      return conflicts ? { kind: 'conflict', conflicts } : { kind: 'error' };
    }
  };

  const anyBusy =
    assignMutation.isPending ||
    rejectMutation.isPending ||
    holdMutation.isPending ||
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
  const queueCounts = reviewQueue?.counts;
  const defaultViewCount = queueCounts
    ? queueCounts.suggestions + queueCounts.held + queueCounts.recurring
    : 0;
  const queueCount = queueCounts
    ? defaultViewCount
    : (summary?.review_count ?? 0) +
      (summary?.held_count ?? 0) +
      (summary?.unknown_group_count ?? 0);

  return (
    <div className="mx-auto max-w-6xl space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold text-gray-900">Voices</h1>
          {summary && (
            <p className="text-sm text-gray-600 tabular-nums">
              {pluralize(summary.identity_count, 'person', 'people')} ·{' '}
              {pluralize(summary.review_count, 'suggestion')} ·{' '}
              {pluralize(summary.unknown_group_count, 'unknown voice')}
              {backfillStatus?.running && (
                <span role="status">
                  {' '}· backfill {backfillStatus.done}/{backfillStatus.total ?? 0}
                </span>
              )}
            </p>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            disabled={anyBusy || backfillStatus?.running}
            onClick={() => backfillMutation.mutate()}
            className="btn btn-ghost btn-sm"
          >
            {backfillStatus?.running ? 'Backfill running' : 'Backfill missing voices'}
          </button>
          <button
            type="button"
            disabled={anyBusy}
            onClick={() => matchMutation.mutate(false)}
            className="btn btn-ghost btn-sm"
          >
            Re-run matching
          </button>
        </div>
      </div>

      <UnmatchedEpisodes episodes={backfillStatus?.unmatched ?? []} />

      <div className="flex items-center gap-2 border-b border-gray-200">
        <button
          type="button"
          onClick={() => selectTab('review')}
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
          onClick={() => selectTab('catalogue')}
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
        <div className="space-y-6">
          <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
            <label className="flex items-center gap-2 text-sm text-gray-700">
              Show
              <select
                value={queueFeedId ?? ''}
                onChange={(e) => {
                  player.stopClip();
                  setQueueFeedId(e.target.value ? Number(e.target.value) : null);
                }}
                className="rounded-md border border-gray-300 bg-surface px-2 py-1 text-sm"
              >
                <option value="">All shows</option>
                {(reviewQueue?.feeds ?? []).map((feed) => (
                  <option key={feed.id} value={feed.id}>
                    {feed.title}
                  </option>
                ))}
              </select>
            </label>
            <label className="flex items-center gap-2 text-sm text-gray-700">
              Sort
              <select
                value={suggestionSort}
                onChange={(e) => setSuggestionSort(e.target.value as SuggestionSort)}
                className="rounded-md border border-gray-300 bg-surface px-2 py-1 text-sm"
              >
                <option value="score">Most likely</option>
                <option value="newest">Newest</option>
              </select>
            </label>
          </div>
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
          {reviewQueue && queueCounts && (
            <>
              {defaultViewCount === 0 && (
                <div className="rounded-lg border border-gray-200 bg-surface p-6 text-center text-sm text-gray-600">
                  Nothing to review.
                </div>
              )}
              {(
                [
                  ['suggestions', 'Suggestions', false],
                  ['held', 'Needs a name', false],
                  ['recurring', 'Recurring voices', false],
                  ['low_confidence', 'Low-confidence suggestions', true],
                  ['guests', 'Guests, one episode', true],
                  ['short', 'Short voices', true],
                ] as const
              ).map(([section, title, collapsible]) => (
                <QueueSection
                  key={`${section}-${queueFeedId ?? 'all'}`}
                  section={section}
                  title={title}
                  count={queueCounts[section]}
                  feedId={queueFeedId}
                  sort={suggestionSort}
                  collapsible={collapsible}
                  identities={reviewQueue.identities}
                  player={player}
                  busy={anyBusy}
                  onAssign={assign}
                  onReject={reject}
                />
              ))}
            </>
          )}
        </div>
      )}

      {activeTab === 'catalogue' && (
        <div className="space-y-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="inline-flex rounded-md border border-gray-200 bg-surface p-0.5">
              <button
                type="button"
                onClick={() => showCatalogueBy('identity')}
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
                onClick={() => showCatalogueBy('feed')}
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
                onChange={(e) => {
                  player.stopClip();
                  setSelectedFeedId(e.target.value);
                }}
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
                onChange={(e) => {
                  player.stopClip();
                  setSearchTerm(e.target.value);
                }}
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
                    onRemove={removeName}
                    onRename={(identityId, name) =>
                      renameMutation.mutate({ identityId, name })
                    }
                    onMerge={merge}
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
                    <AppearanceList
                      rows={group.rows}
                      check={{
                        player,
                        busy: anyBusy,
                        onRemove: (row) => removeName(row, row.identity_name ?? 'this person'),
                      }}
                      leadFor={(row) => row.identity_name}
                      initial={10}
                      noun="appearance"
                      inset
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
