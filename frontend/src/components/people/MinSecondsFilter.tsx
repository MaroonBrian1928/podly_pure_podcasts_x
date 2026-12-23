import { useId } from 'react';

const OPTIONS = [
  { value: 0, label: 'any length' },
  { value: 30, label: '30 s or more' },
  { value: 60, label: '1 min or more' },
  { value: 300, label: '5 min or more' },
  { value: 600, label: '10 min or more' },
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
    : [...OPTIONS, { value, label: `${value} s or more` }];
  return (
    <div className="flex flex-wrap items-center gap-2">
      <label htmlFor={id} className="text-sm text-gray-600">
        Count appearances of
      </label>
      <select
        id={id}
        className="input w-auto min-h-11 text-sm sm:min-h-0"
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
