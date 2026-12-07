import { useCallback, useMemo } from 'react';
import { useTimestampMode } from './useTimestampMode';
import {
  formatBackendDate,
  formatBackendDateTime,
  formatBackendTime,
  type TimestampInput,
} from '../utils/datetime';

export function useTimestampFormatter() {
  const { mode } = useTimestampMode();

  const formatDate = useCallback(
    (value: TimestampInput, options?: Intl.DateTimeFormatOptions) =>
      formatBackendDate(value, mode, options),
    [mode]
  );

  const formatDateTime = useCallback(
    (value: TimestampInput, options?: Intl.DateTimeFormatOptions) =>
      formatBackendDateTime(value, mode, options),
    [mode]
  );

  const formatTime = useCallback(
    (value: TimestampInput, options?: Intl.DateTimeFormatOptions) =>
      formatBackendTime(value, mode, options),
    [mode]
  );

  return useMemo(
    () => ({
      mode,
      formatDate,
      formatDateTime,
      formatTime,
    }),
    [mode, formatDate, formatDateTime, formatTime]
  );
}
