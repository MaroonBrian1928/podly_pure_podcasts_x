import { useId } from 'react';

const OPTIONS = [
  { value: 0, label: 'Show every appearance' },
  { value: 30, label: 'At least 30 s' },
  { value: 60, label: 'At least 1 min' },
  { value: 300, label: 'At least 5 min' },
  { value: 600, label: 'At least 10 min' },
];

/** Hides cameos: only appearances with at least this much speaking time count. */
export default function MinSecondsFilter({
  value,
  onChange,
}: {
  value: number;
  onChange: (value: number) => void;
}) {
  const id = useId();
  const options = OPTIONS.some((o) => o.value === value)
    ? OPTIONS
    : [...OPTIONS, { value, label: `At least ${value} s` }];
  return (
    <div className="flex flex-wrap items-center gap-2">
      <label htmlFor={id} className="text-sm text-gray-600">
        Minimum speaking time
      </label>
      <select
        id={id}
        className="input min-h-11 text-sm sm:min-h-0"
        value={value}
        onChange={(event) => onChange(Number(event.target.value))}
      >
        {options.map((option) => (
          <option key={option.value} value={option.value}>
            {option.label}
          </option>
        ))}
      </select>
    </div>
  );
}
