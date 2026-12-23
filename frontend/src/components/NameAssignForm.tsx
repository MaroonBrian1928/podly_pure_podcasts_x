import { useEffect, useId, useMemo, useRef, useState } from 'react';
import axios from 'axios';
import { toast } from 'react-hot-toast';
import { voicesApi } from '../services/api';

interface NamedIdentity {
  id: number;
  name: string;
}

interface GuessVote {
  episode: string;
  name: string | null;
  confidence: 'high' | 'medium' | 'low';
  evidence: string;
}

interface Guess {
  name: string | null;
  confidence: 'high' | 'medium' | 'low';
  evidence: string;
  identity_id: number | null;
  agreeing: number;
  votes: GuessVote[];
}

const MAX_OPTIONS = 50;

function rankMatches(identities: NamedIdentity[], query: string): NamedIdentity[] {
  const q = query.trim().toLowerCase();
  if (!q) return identities.slice(0, MAX_OPTIONS);
  const prefix: NamedIdentity[] = [];
  const wordPrefix: NamedIdentity[] = [];
  const contains: NamedIdentity[] = [];
  for (const item of identities) {
    const name = item.name.toLowerCase();
    if (name.startsWith(q)) prefix.push(item);
    else if (name.split(/\s+/).some((word) => word.startsWith(q))) wordPrefix.push(item);
    else if (name.includes(q)) contains.push(item);
  }
  return [...prefix, ...wordPrefix, ...contains].slice(0, MAX_OPTIONS);
}

function HighlightedName({ name, query }: { name: string; query: string }) {
  const q = query.trim();
  const at = q ? name.toLowerCase().indexOf(q.toLowerCase()) : -1;
  if (at < 0) return <>{name}</>;
  return (
    <>
      {name.slice(0, at)}
      <span className="font-semibold">{name.slice(at, at + q.length)}</span>
      {name.slice(at + q.length)}
    </>
  );
}

/** Name input that suggests existing people, plus a transcript-based guess. */
export default function NameAssignForm({
  identities,
  voiceprintIds,
  busy,
  placeholder,
  submitLabel,
  submitClassName,
  onAssign,
}: {
  identities: NamedIdentity[];
  voiceprintIds: number[];
  busy: boolean;
  placeholder: string;
  submitLabel: string;
  submitClassName: string;
  /** Resolves true when the name was applied; false keeps the typed name. */
  onAssign: (voiceprintIds: number[], name: string) => Promise<boolean>;
}) {
  const listId = useId();
  const inputRef = useRef<HTMLInputElement>(null);
  const listRef = useRef<HTMLUListElement>(null);
  const [value, setValue] = useState('');
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(-1);
  const [guessing, setGuessing] = useState(false);
  const [guess, setGuess] = useState<Guess | null>(null);
  const [justFilled, setJustFilled] = useState(false);

  useEffect(() => {
    if (!justFilled) return;
    const timer = window.setTimeout(() => setJustFilled(false), 1200);
    return () => window.clearTimeout(timer);
  }, [justFilled]);

  const options = useMemo(() => rankMatches(identities, value), [identities, value]);
  const trimmed = value.trim();
  const existing =
    identities.find((item) => item.name === trimmed) ??
    identities.find((item) => item.name.toLowerCase() === trimmed.toLowerCase());
  const showList = open && options.length > 0;

  const moveTo = (index: number) => {
    setActive(index);
    listRef.current
      ?.querySelector<HTMLElement>(`[data-index="${index}"]`)
      ?.scrollIntoView({ block: 'nearest' });
  };

  const choose = (name: string) => {
    setValue(name);
    setOpen(false);
    setActive(-1);
    inputRef.current?.focus();
  };

  const handleKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      if (!open) setOpen(true);
      if (options.length) moveTo(active < options.length - 1 ? active + 1 : 0);
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      if (!open) setOpen(true);
      if (options.length) moveTo(active > 0 ? active - 1 : options.length - 1);
    } else if (e.key === 'Enter' && showList && active >= 0) {
      e.preventDefault();
      choose(options[active].name);
    } else if (e.key === 'Escape' && open) {
      e.preventDefault();
      setOpen(false);
      setActive(-1);
    }
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!trimmed) return;
    setOpen(false);
    // The server matches names exactly; another spelling would add a second person.
    if (await onAssign(voiceprintIds, existing?.name ?? trimmed)) {
      setValue('');
      setGuess(null);
    }
  };

  const handleGuess = async () => {
    setGuessing(true);
    try {
      const result = await voicesApi.guessName({ voiceprint_ids: voiceprintIds });
      setGuess(result);
      if (result.name) {
        setValue(result.name);
        setJustFilled(true);
        setOpen(false);
        setActive(-1);
      }
    } catch (err) {
      const message = axios.isAxiosError(err)
        ? (err.response?.data?.error ?? 'Could not guess a name.')
        : 'Could not guess a name.';
      toast.error(message);
    } finally {
      setGuessing(false);
    }
  };

  return (
    <form onSubmit={(e) => void handleSubmit(e)} className="space-y-2 pt-1">
      <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
        <div className="relative w-full sm:min-w-[14rem] sm:flex-1">
          <input
            ref={inputRef}
            type="text"
            role="combobox"
            aria-expanded={showList}
            aria-controls={listId}
            aria-autocomplete="list"
            aria-activedescendant={
              showList && active >= 0 ? `${listId}-${active}` : undefined
            }
            autoComplete="off"
            value={value}
            onChange={(e) => {
              setValue(e.target.value);
              setOpen(true);
              setActive(-1);
            }}
            onFocus={() => setOpen(true)}
            onBlur={() => setOpen(false)}
            onKeyDown={handleKeyDown}
            placeholder={placeholder}
            aria-label="Speaker name"
            className={`input w-full text-base transition-shadow duration-300 sm:text-sm ${
              justFilled ? 'ring-2 ring-blue-400 ring-offset-1' : ''
            }`}
          />
          {showList && (
            <ul
              ref={listRef}
              id={listId}
              role="listbox"
              aria-label="Existing people"
              className="absolute left-0 right-0 z-20 mt-1 max-h-60 overflow-auto rounded-md border border-gray-200 bg-surface py-1 text-sm shadow-lg"
            >
              {options.map((item, index) => (
                <li
                  key={item.id}
                  id={`${listId}-${index}`}
                  data-index={index}
                  role="option"
                  aria-selected={index === active}
                  onMouseDown={(e) => e.preventDefault()}
                  onMouseEnter={() => setActive(index)}
                  onClick={() => choose(item.name)}
                  className={`cursor-pointer px-3 py-2.5 text-gray-900 sm:py-1.5 ${
                    index === active ? 'bg-blue-50 text-blue-900' : ''
                  }`}
                >
                  <HighlightedName name={item.name} query={value} />
                </li>
              ))}
            </ul>
          )}
        </div>
        <button
          type="button"
          onClick={handleGuess}
          disabled={busy || guessing}
          aria-busy={guessing}
          className="btn btn-secondary btn-sm min-h-11 touch-manipulation justify-center gap-2 transition-transform duration-100 active:scale-95 motion-reduce:transform-none sm:min-h-0"
        >
          {guessing && (
            <span
              aria-hidden="true"
              className="h-3.5 w-3.5 shrink-0 animate-spin rounded-full border-2 border-current border-t-transparent motion-reduce:animate-none"
            />
          )}
          {guessing ? 'Reading transcript…' : 'Guess name'}
        </button>
        <button
          type="submit"
          disabled={busy || !trimmed}
          className={`${submitClassName} min-h-11 justify-center sm:min-h-0`}
        >
          {submitLabel}
        </button>
      </div>
      {trimmed && !existing && !showList && (
        <p className="text-xs text-gray-500">New person: “{trimmed}”</p>
      )}
      {guess && (
        <div className="space-y-0.5 break-words text-xs text-gray-600" aria-live="polite">
          <p>
            {guess.name ? (
              <>
                Guessed <span className="font-medium text-gray-900">{guess.name}</span> (
                {guess.agreeing} of {guess.votes.length}{' '}
                {guess.votes.length === 1 ? 'episode' : 'episodes'}, {guess.confidence} confidence
                {guess.identity_id !== null ? ', existing person' : ''})
              </>
            ) : (
              'No name found in the transcript'
            )}
            {guess.evidence ? <> · “{guess.evidence}”</> : null}
          </p>
          {guess.votes
            .filter((vote) => vote.name?.toLowerCase() !== guess.name?.toLowerCase())
            .map((vote) => (
              <p key={vote.episode} className="text-gray-500">
                {vote.episode}: {vote.name ?? 'no name'}
                {vote.evidence ? <> · “{vote.evidence}”</> : null}
              </p>
            ))}
        </div>
      )}
    </form>
  );
}
