import { useTheme, type ThemePreference } from '../contexts/ThemeContext';
import { MonitorIcon, MoonIcon, SunIcon } from './icons';

type ThemeToggleProps = {
  className?: string;
};

const PREFERENCE_LABELS: Record<ThemePreference, string> = {
  system: 'System',
  light: 'Light',
  dark: 'Dark',
};

export default function ThemeToggle({ className = '' }: ThemeToggleProps) {
  const { preference, resolvedTheme, cycleTheme, nextPreference } = useTheme();

  const current =
    preference === 'system'
      ? `System (${PREFERENCE_LABELS[resolvedTheme]})`
      : PREFERENCE_LABELS[preference];
  const title = `Theme: ${current}. Switch to ${PREFERENCE_LABELS[nextPreference]}.`;

  const Icon =
    preference === 'system' ? MonitorIcon : preference === 'dark' ? MoonIcon : SunIcon;

  return (
    <>
      <button
        type="button"
        onClick={cycleTheme}
        className={`btn btn-secondary btn-icon ${className}`.trim()}
        aria-label={title}
        title={title}
        data-theme-preference={preference}
      >
        <Icon className="h-4 w-4" />
      </button>
      <span className="sr-only" aria-live="polite">
        {`Theme: ${current}`}
      </span>
    </>
  );
}
