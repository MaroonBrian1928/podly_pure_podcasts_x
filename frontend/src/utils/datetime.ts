// The Flask backend serializes naive UTC datetimes via `.isoformat()`, which
// produces strings like "2026-05-15T00:57:44.123456" with no timezone marker.
// `new Date()` treats those as local time, which is wrong. This helper appends
// a `Z` when an ISO string lacks an offset so the Date is anchored to UTC and
// then rendered in either the user's local timezone or 24-hour UTC.

export type TimestampMode = 'local' | 'utc';
export type TimestampInput = string | number | Date | null | undefined;

const ISO_DATE_PREFIX_RE = /^\d{4}-\d{2}-\d{2}/;
const DATE_ONLY_RE = /^\d{4}-\d{2}-\d{2}$/;
const SPACE_DATETIME_RE = /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?$/;
const TZ_SUFFIX_RE = /(Z|[+-]\d{2}(?::?\d{2})?)$/i;
const OFFSET_NO_COLON_RE = /([+-]\d{2})(\d{2})$/;

function normalizeBackendTimestamp(raw: string): string {
  let value = raw.trim();

  if (SPACE_DATETIME_RE.test(value)) {
    value = value.replace(' ', 'T');
  } else if (DATE_ONLY_RE.test(value)) {
    value = `${value}T00:00:00`;
  }

  if (ISO_DATE_PREFIX_RE.test(value)) {
    if (OFFSET_NO_COLON_RE.test(value)) {
      value = value.replace(OFFSET_NO_COLON_RE, '$1:$2');
    }

    if (!TZ_SUFFIX_RE.test(value)) {
      value = `${value}Z`;
    }
  }

  return value;
}

export function parseBackendDate(value: TimestampInput): Date | null {
  if (value === null || value === undefined || value === '') {
    return null;
  }

  if (value instanceof Date) {
    return Number.isFinite(value.getTime()) ? new Date(value.getTime()) : null;
  }

  if (typeof value === 'number') {
    const date = new Date(value);
    return Number.isFinite(date.getTime()) ? date : null;
  }

  const normalized = normalizeBackendTimestamp(value);
  if (!normalized) {
    return null;
  }

  const date = new Date(normalized);
  return Number.isFinite(date.getTime()) ? date : null;
}

function withModeTimezone(
  mode: TimestampMode,
  options: Intl.DateTimeFormatOptions,
  includeTime: boolean,
): Intl.DateTimeFormatOptions {
  if (mode === 'utc') {
    const next: Intl.DateTimeFormatOptions = {
      ...options,
      timeZone: 'UTC',
    };
    if (includeTime) {
      delete next.hour12;
      next.hourCycle = 'h23';
    }
    return next;
  }
  return options;
}

export function formatBackendDateTime(
  value: TimestampInput,
  mode: TimestampMode = 'local',
  options?: Intl.DateTimeFormatOptions,
): string {
  if (value === null || value === undefined || value === '') {
    return '—';
  }
  const date = parseBackendDate(value);
  if (!date) {
    return String(value);
  }
  const formatted = date.toLocaleString(
    undefined,
    withModeTimezone(mode, options ?? {}, true),
  );
  return mode === 'utc' ? `${formatted} UTC` : formatted;
}

export function formatBackendDate(
  value: TimestampInput,
  mode: TimestampMode = 'local',
  options: Intl.DateTimeFormatOptions = { year: 'numeric', month: 'short', day: 'numeric' },
): string {
  if (value === null || value === undefined || value === '') {
    return '—';
  }
  const date = parseBackendDate(value);
  if (!date) {
    return String(value);
  }
  return date.toLocaleDateString(
    undefined,
    withModeTimezone(mode, options, false),
  );
}

export function formatBackendTime(
  value: TimestampInput,
  mode: TimestampMode = 'local',
  options: Intl.DateTimeFormatOptions = { hour: 'numeric', minute: '2-digit' },
): string {
  if (value === null || value === undefined || value === '') {
    return '';
  }
  const date = parseBackendDate(value);
  if (!date) {
    return String(value);
  }
  const formatted = date.toLocaleTimeString(
    undefined,
    withModeTimezone(mode, options, true),
  );
  return mode === 'utc' ? `${formatted} UTC` : formatted;
}

export function backendDateMs(value: TimestampInput): number {
  const date = parseBackendDate(value);
  return date ? date.getTime() : NaN;
}

export function formatDuration(ms: number): string {
  if (!Number.isFinite(ms) || ms < 0) {
    return '—';
  }
  const totalSeconds = Math.floor(ms / 1000);
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  if (hours > 0) {
    return `${hours}h ${minutes}m ${seconds.toString().padStart(2, '0')}s`;
  }
  if (minutes > 0) {
    return `${minutes}m ${seconds.toString().padStart(2, '0')}s`;
  }
  return `${seconds}s`;
}
