import { api } from './api';

export interface PersonSummary {
  identity_id: number;
  name: string;
  episode_count: number;
  feed_count: number;
  speaking_seconds: number;
  last_appearance: string | null;
}

export interface PersonAppearance {
  post_id: number;
  post_guid: string;
  post_title: string;
  release_date: string | null;
  feed_id: number;
  feed_title: string | null;
  speaker_labels: string[];
  match_status: 'verified' | 'auto';
  speaking_seconds: number;
  episode_speech_seconds: number;
  share: number;
  removed_seconds: number | null;
  audio_available: boolean;
}

export interface PersonAnalytics {
  totals: {
    episodes: number;
    feeds: number;
    speaking_seconds: number;
    removed_seconds: number;
    removed_known_episodes: number;
    removed_share: number | null;
  };
  by_month: { month: string; episodes: number; speaking_seconds: number; average_share: number }[];
  co_speakers: { identity_id: number; name: string; shared_episodes: number }[];
  coverage: { processed_episodes: number; episodes_with_voices: number };
}

export interface PersonDetail {
  identity: { identity_id: number; name: string };
  appearances: PersonAppearance[];
  analytics: PersonAnalytics;
}

export const peopleApi = {
  list: async (minSeconds: number): Promise<PersonSummary[]> => {
    const response = await api.get<{ people: PersonSummary[] }>('/api/people', {
      params: { min_seconds: minSeconds },
      withCredentials: true,
    });
    return response.data.people;
  },
  get: async (identityId: number, minSeconds: number): Promise<PersonDetail> => {
    const response = await api.get<PersonDetail>(`/api/people/${identityId}`, {
      params: { min_seconds: minSeconds },
      withCredentials: true,
    });
    return response.data;
  },
};
