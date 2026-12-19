interface SpeakerBreakdownEntry {
  speaker_label?: string | null;
  speaker_identity?: string | null;
  speaker_identity_status?: string | null;
  speaking_time_seconds: number;
  speaking_percentage: number;
  segment_count: number;
}

const getIdentityStatusBadgeClass = (status: string) => {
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
};

export interface SpeakerCutAnomaly {
  identity_id: number;
  name: string;
  speech_seconds: number;
  removed_seconds: number;
  cut_share: number;
  typical_share: number;
  history_episodes: number;
}

interface SpeakerTimeBreakdownProps {
  speakerBreakdown?: SpeakerBreakdownEntry[];
  speakerCutAnomalies?: SpeakerCutAnomaly[];
}

const formatPercent = (share: number) => `${Math.round(share * 100)}%`;

const formatSpeakingTime = (seconds: number) => {
  if (seconds < 60) {
    const roundedSeconds = seconds >= 10
      ? Math.round(seconds)
      : Math.round(seconds * 10) / 10;
    return Number.isInteger(roundedSeconds)
      ? `${roundedSeconds.toFixed(0)}s`
      : `${roundedSeconds.toFixed(1)}s`;
  }

  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  const secs = Math.round(seconds % 60);

  if (hours > 0) {
    return `${hours}h ${minutes}m ${secs}s`;
  }

  return `${minutes}m ${secs}s`;
};

export default function SpeakerTimeBreakdown({
  speakerBreakdown = [],
  speakerCutAnomalies = [],
}: SpeakerTimeBreakdownProps) {
  if (speakerBreakdown.length === 0) {
    return null;
  }

  const totalSpeakingTimeSeconds = speakerBreakdown.reduce(
    (sum, speaker) => sum + speaker.speaking_time_seconds,
    0
  );

  return (
    <div>
      <div className="mb-4 flex flex-col gap-2 text-left sm:flex-row sm:items-end sm:justify-between">
        <div>
          <h3 className="font-semibold text-gray-900">Speaker speaking time</h3>
          <p className="text-sm text-gray-500">
            Derived from transcript segment durations in the LLM transcription flow.
          </p>
        </div>
        <div className="text-sm text-gray-600">
          Total tracked: <span className="font-semibold text-gray-900">{formatSpeakingTime(totalSpeakingTimeSeconds)}</span>
        </div>
      </div>

      {speakerCutAnomalies.length > 0 && (
        <div className="mb-4 space-y-2 text-left">
          {speakerCutAnomalies.map((anomaly) => (
            <div
              key={anomaly.identity_id}
              role="status"
              className="rounded-lg border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-800"
            >
              {anomaly.name} lost {formatPercent(anomaly.cut_share)} of their speech in this
              episode (usually about {formatPercent(anomaly.typical_share)} across{' '}
              {anomaly.history_episodes} earlier episodes). Check the removed segments.
            </div>
          ))}
        </div>
      )}

      <div className="overflow-hidden rounded-lg border border-gray-200 bg-surface">
        <div className="overflow-x-auto">
          <table className="min-w-full divide-y divide-gray-200">
            <thead>
              <tr>
                <th className="px-4 py-3 text-left text-xs font-medium text-gray-600">Speaker</th>
                <th className="px-4 py-3 text-right text-xs font-medium text-gray-600">Speaking time</th>
                <th className="px-4 py-3 text-right text-xs font-medium text-gray-600">Share</th>
                <th className="px-4 py-3 text-right text-xs font-medium text-gray-600">Segments</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-gray-200 bg-surface">
              {speakerBreakdown.map((speaker) => {
                const displayName =
                  speaker.speaker_identity || speaker.speaker_label || 'Unlabeled speaker';
                const showRawLabel = Boolean(
                  speaker.speaker_identity &&
                  speaker.speaker_label &&
                  speaker.speaker_identity !== speaker.speaker_label
                );

                return (
                  <tr key={speaker.speaker_label || 'unlabeled-speaker'} className="hover:bg-gray-50">
                    <td className="px-4 py-3 text-sm text-gray-900">
                      <div className="inline-flex flex-wrap items-center gap-1.5">
                        <span className="inline-flex items-center rounded-full border border-gray-200 bg-gray-100 px-2.5 py-1 text-xs font-medium text-gray-700">
                          {displayName}
                        </span>
                        {showRawLabel && (
                          <span className="text-xs text-gray-500">
                            {speaker.speaker_label}
                          </span>
                        )}
                        {speaker.speaker_identity_status && (
                          <span
                            className={`inline-flex items-center rounded-full border px-2 py-0.5 text-[11px] font-medium ${getIdentityStatusBadgeClass(
                              speaker.speaker_identity_status
                            )}`}
                          >
                            {speaker.speaker_identity_status}
                          </span>
                        )}
                      </div>
                    </td>
                    <td className="px-4 py-3 text-right text-sm font-medium tabular-nums text-gray-900">
                      {formatSpeakingTime(speaker.speaking_time_seconds)}
                    </td>
                    <td className="px-4 py-3 text-right text-sm tabular-nums text-gray-600">
                      {speaker.speaking_percentage.toFixed(1)}%
                    </td>
                    <td className="px-4 py-3 text-right text-sm tabular-nums text-gray-600">
                      {speaker.segment_count}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}
