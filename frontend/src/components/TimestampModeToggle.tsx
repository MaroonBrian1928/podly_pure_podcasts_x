import { useTimestampMode } from '../hooks/useTimestampMode';

interface TimestampModeToggleProps {
  className?: string;
}

export default function TimestampModeToggle({ className = '' }: TimestampModeToggleProps) {
  const { mode, toggleMode } = useTimestampMode();
  const isUtc = mode === 'utc';
  const title = isUtc ? 'Switch timestamps to local time' : 'Switch timestamps to UTC';

  return (
    <button
      type="button"
      onClick={toggleMode}
      className={`btn btn-secondary min-w-[5.75rem] px-2.5 text-xs ${className}`.trim()}
      aria-pressed={isUtc}
      title={title}
    >
      Time: {isUtc ? 'UTC' : 'Local'}
    </button>
  );
}
