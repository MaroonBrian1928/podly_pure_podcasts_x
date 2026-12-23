import { api } from './api';

export interface SpeechSearchResult {
  post_id: number;
  post_guid: string;
  post_title: string;
  feed_id: number;
  feed_title: string | null;
  release_date: string | null;
  segment_id: number;
  text: string;
  original_start: number;
  original_end: number;
  processed_start: number | null;
  processed_end: number | null;
  /** Whole line removed with an ad; false when timing is just unavailable. */
  cut: boolean;
  audio_url: string | null;
  /** Timing comes from rebuilt ad cuts and can be a few seconds off. */
  approximate: boolean;
}

export interface SpeechSearchResponse {
  results: SpeechSearchResult[];
  truncated: boolean;
}

export const speechSearchApi = {
  search: async (
    identityId: number,
    query: string,
    limit = 50
  ): Promise<SpeechSearchResponse> => {
    const response = await api.get(`/api/people/${identityId}/speech`, {
      params: { q: query, limit },
    });
    return response.data;
  },
};
