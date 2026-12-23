import axios from 'axios';
import { diagnostics } from '../utils/diagnostics';
import type {
  Feed,
  FeedSettingsUpdate,
  Episode,
  Job,
  JobManagerStatus,
  JobStageEvent,
  FailedJobsResponse,
  CleanupPreview,
  CleanupRunResult,
  CombinedConfig,
  LLMConfig,
  WhisperConfig,
  PodcastSearchResult,
  ConfigResponse,
  BillingSummary,
  LandingStatus,
  PagedResult,
  CostSummary,
  CallLog,
  EstimatedCostBackfillResult,
  TokenBackfillResult,
  FeedSubscribersResponse,
  WrappedSummary,
} from '../types';

const API_BASE_URL = '';

export const api = axios.create({
  baseURL: API_BASE_URL,
  withCredentials: true,
});

api.interceptors.response.use(
  (response) => response,
  (error) => {
    try {
      const cfg = error?.config;
      const method = (cfg?.method ?? 'GET').toUpperCase();
      const url = cfg?.url ?? '(unknown url)';
      const status = error?.response?.status as number | undefined;
      const responseData = error?.response?.data;

      const details = {
        method,
        url,
        status,
        response: responseData,
      };

      diagnostics.add('error', `HTTP error ${status ?? 'NETWORK'} ${method} ${url}`, details);
    } catch {
      // ignore
    }

    return Promise.reject(error);
  }
);

const buildAbsoluteUrl = (path: string): string => {
  if (/^https?:\/\//i.test(path)) {
    return path;
  }

  const origin = API_BASE_URL || window.location.origin;
  if (path.startsWith('/')) {
    return `${origin}${path}`;
  }
  return `${origin}/${path}`;
};

const postApiPath = (guid: string, suffix: string): string =>
  `/api/posts/${encodeURIComponent(guid)}${suffix}`;

export const feedsApi = {
  getFeeds: async (): Promise<Feed[]> => {
    const response = await api.get('/feeds');
    return response.data;
  },

  getFeedPosts: async (
    feedId: number,
    options?: { page?: number; pageSize?: number; whitelistedOnly?: boolean }
  ): Promise<PagedResult<Episode>> => {
    const response = await api.get(`/api/feeds/${feedId}/posts`, {
      params: {
        page: options?.page,
        page_size: options?.pageSize,
        whitelisted_only: options?.whitelistedOnly,
      },
    });
    return response.data;
  },

  addFeed: async (url: string): Promise<void> => {
    const formData = new FormData();
    formData.append('url', url);
    await api.post('/feed', formData);
  },

  deleteFeed: async (feedId: number): Promise<void> => {
    await api.delete(`/feed/${feedId}`);
  },

  refreshFeed: async (
    feedId: number
  ): Promise<{ status: string; message?: string }> => {
    const response = await api.post(`/api/feeds/${feedId}/refresh`);
    return response.data;
  },

  refreshAllFeeds: async (): Promise<{
    status: string;
    feeds_refreshed: number;
    jobs_enqueued: number;
  }> => {
    const response = await api.post('/api/feeds/refresh-all');
    return response.data;
  },

  togglePostWhitelist: async (
    guid: string,
    whitelisted: boolean,
    triggerProcessing = false
  ): Promise<{ processing_job?: { status: string; job_id?: string; message?: string } }> => {
    const response = await api.post(postApiPath(guid, '/whitelist'), {
      whitelisted,
      trigger_processing: triggerProcessing,
    });
    return response.data;
  },

  toggleAllPostsWhitelist: async (feedId: number): Promise<{ message: string; whitelisted_count: number; total_count: number; all_whitelisted: boolean }> => {
    const response = await api.post(`/api/feeds/${feedId}/toggle-whitelist-all`);
    return response.data;
  },

  joinFeed: async (feedId: number): Promise<Feed> => {
    const response = await api.post(`/api/feeds/${feedId}/join`);
    return response.data;
  },

  exitFeed: async (feedId: number): Promise<Feed> => {
    const response = await api.post(`/api/feeds/${feedId}/exit`);
    return response.data;
  },

  leaveFeed: async (feedId: number): Promise<{ status: string; feed_id: number }> => {
    const response = await api.post(`/api/feeds/${feedId}/leave`);
    return response.data;
  },

  updateFeedSettings: async (feedId: number, settings: FeedSettingsUpdate): Promise<Feed> => {
    const response = await api.patch(`/api/feeds/${feedId}/settings`, settings);
    return response.data;
  },

  getSubscribers: async (feedId: number): Promise<FeedSubscribersResponse> => {
    const response = await api.get(`/api/feeds/${feedId}/subscribers`);
    return response.data;
  },

  getProcessingEstimate: async (guid: string): Promise<{
    post_guid: string;
    estimated_minutes: number;
    can_process: boolean;
    reason: string | null;
  }> => {
    const response = await api.get(postApiPath(guid, '/processing-estimate'));
    return response.data;
  },

  searchFeeds: async (
    term: string
  ): Promise<{
    results: PodcastSearchResult[];
    total: number;
  }> => {
    const response = await api.get('/api/feeds/search', {
      params: { term },
    });
    return response.data;
  },

  // New post processing methods
  processPost: async (guid: string): Promise<{ status: string; job_id?: string; message: string; download_url?: string }> => {
    const response = await api.post(postApiPath(guid, '/process'));
    return response.data;
  },

  reprocessPost: async (guid: string): Promise<{ status: string; job_id?: string; message: string; download_url?: string }> => {
    const response = await api.post(postApiPath(guid, '/reprocess'));
    return response.data;
  },

  reprocessPostKeepTranscript: async (
    guid: string
  ): Promise<{ status: string; job_id?: string; message: string; download_url?: string }> => {
    const response = await api.post(postApiPath(guid, '/reprocess/keep-transcript'));
    return response.data;
  },

  troubleshootPost: async (
    guid: string,
    jobId?: string
  ): Promise<{ ok: boolean; explanation?: string | null; message?: string; error?: string; used_traceback?: boolean }> => {
    const response = await api.post(postApiPath(guid, '/troubleshoot'), jobId ? { job_id: jobId } : {});
    return response.data;
  },

  getPostStatus: async (guid: string): Promise<{
    status: string;
    step: number;
    step_name: string;
    total_steps: number;
    progress_percentage?: number;
    message: string;
    download_url?: string;
    error?: string;
    service_tier?: {
      label: string;
      latest: string;
      mixed: boolean;
      in_flight?: {
        status: 'pending' | 'retrying';
        attempt: number;
        max_retries?: number;
        backoff_until?: string;
        call_label?: string;
      };
    };
    stage_history?: JobStageEvent[];
    started_at?: string | null;
    completed_at?: string | null;
  }> => {
    const response = await api.get(postApiPath(guid, '/status'));
    return response.data;
  },

  // Get audio URL for post
  getPostAudioUrl: (guid: string): string => {
    return buildAbsoluteUrl(postApiPath(guid, '/audio'));
  },

  getPostChapters: async (guid: string): Promise<{
    chapters: Array<{
      title: string;
      start_time: number;
      end_time: number;
    }>;
  }> => {
    const response = await api.get(postApiPath(guid, '/chapters'));
    return response.data;
  },

  // Get download URL for processed post
  getPostDownloadUrl: (guid: string): string => {
    return buildAbsoluteUrl(postApiPath(guid, '/download'));
  },

  // Get download URL for original post
  getPostOriginalDownloadUrl: (guid: string): string => {
    return buildAbsoluteUrl(postApiPath(guid, '/download/original'));
  },

  // Download processed post
  downloadPost: async (guid: string): Promise<void> => {
    const response = await api.get(postApiPath(guid, '/download'), {
      responseType: 'blob',
    });

    const blob = new Blob([response.data], { type: 'audio/mpeg' });
    const url = window.URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = `${guid}.mp3`;
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    window.URL.revokeObjectURL(url);
  },

  // Download original post
  downloadOriginalPost: async (guid: string): Promise<void> => {
    const response = await api.get(postApiPath(guid, '/download/original'), {
      responseType: 'blob',
    });

    const blob = new Blob([response.data], { type: 'audio/mpeg' });
    const url = window.URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = `${guid}_original.mp3`;
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    window.URL.revokeObjectURL(url);
  },

  createProtectedFeedShareLink: async (
    feedId: number
  ): Promise<{ url: string; feed_token: string; feed_secret: string; feed_id: number }> => {
    const response = await api.post(`/api/feeds/${feedId}/share-link`);
    return response.data;
  },

  // Get processing stats for post
  getPostStats: async (guid: string): Promise<{
    post: {
      guid: string;
      title: string;
      duration: number | null;
      release_date: string | null;
      whitelisted: boolean;
      has_processed_audio: boolean;
    };
    ad_detection_strategy: 'llm' | 'chapter' | 'chapter_insert';
    processing_stats: {
      total_segments: number;
      total_model_calls: number;
      total_identifications: number;
      audio_segments_count?: number;
      content_segments: number;
      ad_segments_count: number;
      ad_percentage: number;
      estimated_cost?: number;
      estimated_ad_time_seconds: number;
      original_duration_seconds: number;
      edited_duration_seconds?: number;
      ad_blocks?: Array<{
        start_time: number;
        end_time: number;
      }>;
      edited_ad_markers?: Array<{
        edited_start_time: number;
        edited_end_time: number;
        original_start_time: number;
        original_end_time: number;
        removed_duration_seconds: number;
      }>;
      has_bleep_windows?: boolean;
      bleeped_time_seconds?: number;
      bleeped_percentage?: number;
      bleep_windows?: Array<{
        start_time: number;
        end_time: number;
      }>;
      edited_bleep_windows?: Array<{
        edited_start_time: number;
        edited_end_time: number;
        original_start_time: number;
        original_end_time: number;
      }>;
      speaker_breakdown?: Array<{
        speaker_label: string | null;
        speaker_identity?: string | null;
        speaker_identity_status?: string | null;
        speaking_time_seconds: number;
        speaking_percentage: number;
        segment_count: number;
      }>;
      model_call_statuses: Record<string, number>;
      model_types: Record<string, number>;
    };
    speaker_cut_anomalies?: Array<{
      identity_id: number;
      name: string;
      speaker_labels: string[];
      speech_seconds: number;
      removed_seconds: number;
      cut_share: number;
      typical_share: number;
      history_episodes: number;
    }>;
    model_calls: Array<{
      id: number;
      model_name: string;
      status: string;
      segment_range: string;
      first_segment_sequence_num: number;
      last_segment_sequence_num: number;
      timestamp: string | null;
      retry_attempts: number;
      retry_count: number;
      error_message: string | null;
      prompt: string | null;
      response: string | null;
      service_tier: string | null;
      prompt_tokens: number | null;
      cached_prompt_tokens: number | null;
      completion_tokens: number | null;
      total_tokens: number | null;
      estimated_cost_usd?: number | null;
    }>;
    transcript_segments: Array<{
      id: number;
      sequence_num: number;
      start_time: number;
      end_time: number;
      speaker_label?: string | null;
      speaker_identity?: string | null;
      speaker_identity_status?: string | null;
      text: string;
      primary_label: 'ad' | 'content';
      mixed: boolean;
      identifications: Array<{
        id: number;
        label: string;
        confidence: number | null;
        model_call_id: number;
      }>;
    }>;
    audio_segments: Array<{
      id: number;
      start_time: number;
      end_time: number;
      label: string;
      model_call_id: number | null;
    }>;
    identifications: Array<{
      id: number;
      transcript_segment_id: number;
      label: string;
      confidence: number | null;
      model_call_id: number;
      segment_sequence_num: number;
      segment_start_time: number;
      segment_end_time: number;
      segment_text: string;
      mixed: boolean;
    }>;
    related_logs: {
      latest_job_id: string | null;
      entries: Array<{
        timestamp: string;
        level: string;
        stage: string;
        message: string;
        job_id: string | null;
        step_name: string | null;
      }>;
    };
    debug_info?: {
      post_id: number;
      feed_id: number;
      guid: string;
      download_url: string;
      download_count: number | null;
      has_processed_audio: boolean;
      has_unprocessed_audio: boolean;
      processed_audio: {
        path: string | null;
        absolute_path: string | null;
        exists: boolean;
        is_file: boolean;
        size_bytes: number | null;
        error?: string;
      };
      unprocessed_audio: {
        path: string | null;
        absolute_path: string | null;
        exists: boolean;
        is_file: boolean;
        size_bytes: number | null;
        error?: string;
      };
      processed_audio_path_candidates: Array<{
        path: string;
        exists: boolean;
        size_bytes: number | null;
        error?: string;
      }>;
      processing_roots: {
        in_root: string;
        srv_root: string;
      };
      record_counts: {
        transcript_segments: number;
        model_calls: number;
        identifications: number;
      };
    };
    chapters: {
      total_chapters: number;
      chapters_kept: number;
      chapters_removed: number;
      filter_strings: string[];
      chapters: Array<{
        title: string;
        start_time: number;
        end_time: number;
        label: 'content' | 'ad';
      }>;
      note?: string;
    } | null;
  }> => {
    const response = await api.get(postApiPath(guid, '/stats'));
    return response.data;
  },

  // Legacy aliases for backward compatibility
  getFeedEpisodes: async (
    feedId: number,
    options?: { page?: number; pageSize?: number; whitelistedOnly?: boolean }
  ): Promise<PagedResult<Episode>> => {
    return feedsApi.getFeedPosts(feedId, options);
  },

  toggleEpisodeWhitelist: async (guid: string, whitelisted: boolean): Promise<{ processing_job?: { status: string; job_id?: string; message?: string } }> => {
    return feedsApi.togglePostWhitelist(guid, whitelisted);
  },

  toggleAllEpisodesWhitelist: async (feedId: number): Promise<{ message: string; whitelisted_count: number; total_count: number; all_whitelisted: boolean }> => {
    return feedsApi.toggleAllPostsWhitelist(feedId);
  },

  processEpisode: async (guid: string): Promise<{ status: string; job_id?: string; message: string; download_url?: string }> => {
    return feedsApi.processPost(guid);
  },

  getEpisodeStatus: async (guid: string): Promise<{
    status: string;
    step: number;
    step_name: string;
    total_steps: number;
    progress_percentage?: number;
    message: string;
    download_url?: string;
    error?: string;
    service_tier?: {
      label: string;
      latest: string;
      mixed: boolean;
      in_flight?: {
        status: 'pending' | 'retrying';
        attempt: number;
        max_retries?: number;
        backoff_until?: string;
        call_label?: string;
      };
    };
    stage_history?: JobStageEvent[];
    started_at?: string | null;
    completed_at?: string | null;
  }> => {
    return feedsApi.getPostStatus(guid);
  },

  getEpisodeAudioUrl: (guid: string): string => {
    return feedsApi.getPostAudioUrl(guid);
  },

  getEpisodeStats: async (guid: string): Promise<{
    post: {
      guid: string;
      title: string;
      duration: number | null;
      release_date: string | null;
      whitelisted: boolean;
      has_processed_audio: boolean;
    };
    processing_stats: {
      total_segments: number;
      total_model_calls: number;
      total_identifications: number;
      audio_segments_count?: number;
      content_segments: number;
      ad_segments_count: number;
      ad_percentage: number;
      estimated_cost?: number;
      estimated_ad_time_seconds: number;
      original_duration_seconds: number;
      edited_duration_seconds?: number;
      ad_blocks?: Array<{
        start_time: number;
        end_time: number;
      }>;
      edited_ad_markers?: Array<{
        edited_start_time: number;
        edited_end_time: number;
        original_start_time: number;
        original_end_time: number;
        removed_duration_seconds: number;
      }>;
      has_bleep_windows?: boolean;
      bleeped_time_seconds?: number;
      bleeped_percentage?: number;
      bleep_windows?: Array<{
        start_time: number;
        end_time: number;
      }>;
      edited_bleep_windows?: Array<{
        edited_start_time: number;
        edited_end_time: number;
        original_start_time: number;
        original_end_time: number;
      }>;
      speaker_breakdown?: Array<{
        speaker_label: string | null;
        speaker_identity?: string | null;
        speaker_identity_status?: string | null;
        speaking_time_seconds: number;
        speaking_percentage: number;
        segment_count: number;
      }>;
      model_call_statuses: Record<string, number>;
      model_types: Record<string, number>;
    };
    speaker_cut_anomalies?: Array<{
      identity_id: number;
      name: string;
      speaker_labels: string[];
      speech_seconds: number;
      removed_seconds: number;
      cut_share: number;
      typical_share: number;
      history_episodes: number;
    }>;
    model_calls: Array<{
      id: number;
      model_name: string;
      status: string;
      segment_range: string;
      first_segment_sequence_num: number;
      last_segment_sequence_num: number;
      timestamp: string | null;
      retry_attempts: number;
      retry_count: number;
      error_message: string | null;
      prompt: string | null;
      response: string | null;
      service_tier: string | null;
      prompt_tokens: number | null;
      cached_prompt_tokens: number | null;
      completion_tokens: number | null;
      total_tokens: number | null;
      estimated_cost_usd?: number | null;
    }>;
    transcript_segments: Array<{
      id: number;
      sequence_num: number;
      start_time: number;
      end_time: number;
      speaker_label?: string | null;
      speaker_identity?: string | null;
      speaker_identity_status?: string | null;
      text: string;
      primary_label: 'ad' | 'content';
      mixed: boolean;
      identifications: Array<{
        id: number;
        label: string;
        confidence: number | null;
        model_call_id: number;
      }>;
    }>;
    audio_segments: Array<{
      id: number;
      start_time: number;
      end_time: number;
      label: string;
      model_call_id: number | null;
    }>;
    identifications: Array<{
      id: number;
      transcript_segment_id: number;
      label: string;
      confidence: number | null;
      model_call_id: number;
      segment_sequence_num: number;
      segment_start_time: number;
      segment_end_time: number;
      segment_text: string;
      mixed: boolean;
    }>;
    related_logs: {
      latest_job_id: string | null;
      entries: Array<{
        timestamp: string;
        level: string;
        stage: string;
        message: string;
        job_id: string | null;
        step_name: string | null;
      }>;
    };
    debug_info?: {
      post_id: number;
      feed_id: number;
      guid: string;
      download_url: string;
      download_count: number | null;
      has_processed_audio: boolean;
      has_unprocessed_audio: boolean;
      processed_audio: {
        path: string | null;
        absolute_path: string | null;
        exists: boolean;
        is_file: boolean;
        size_bytes: number | null;
        error?: string;
      };
      unprocessed_audio: {
        path: string | null;
        absolute_path: string | null;
        exists: boolean;
        is_file: boolean;
        size_bytes: number | null;
        error?: string;
      };
      processed_audio_path_candidates: Array<{
        path: string;
        exists: boolean;
        size_bytes: number | null;
        error?: string;
      }>;
      processing_roots: {
        in_root: string;
        srv_root: string;
      };
      record_counts: {
        transcript_segments: number;
        model_calls: number;
        identifications: number;
      };
    };
  }> => {
    return feedsApi.getPostStats(guid);
  },

  // Legacy download aliases
  downloadEpisode: async (guid: string): Promise<void> => {
    return feedsApi.downloadPost(guid);
  },

  downloadOriginalEpisode: async (guid: string): Promise<void> => {
    return feedsApi.downloadOriginalPost(guid);
  },

  getEpisodeDownloadUrl: (guid: string): string => {
    return feedsApi.getPostDownloadUrl(guid);
  },

  getEpisodeOriginalDownloadUrl: (guid: string): string => {
    return feedsApi.getPostOriginalDownloadUrl(guid);
  },

  getAggregateFeedLink: async (): Promise<{ url: string }> => {
    const response = await api.post('/api/user/aggregate-link');
    return response.data;
  },
};

export const authApi = {
  getStatus: async (): Promise<{
    require_auth: boolean;
    landing_page_enabled?: boolean;
    show_discord_integration?: boolean;
    show_report_issue_button?: boolean;
  }> => {
    const response = await api.get('/api/auth/status');
    return response.data;
  },

  login: async (username: string, password: string): Promise<{ user: { id: number; username: string; role: string } }> => {
    const response = await api.post('/api/auth/login', { username, password });
    return response.data;
  },

  logout: async (): Promise<void> => {
    await api.post('/api/auth/logout');
  },

  getCurrentUser: async (): Promise<{ user: { id: number; username: string; role: string } }> => {
    const response = await api.get('/api/auth/me');
    return response.data;
  },

  changePassword: async (payload: { current_password: string; new_password: string }): Promise<{ status: string }> => {
    const response = await api.post('/api/auth/change-password', payload);
    return response.data;
  },

  listUsers: async (): Promise<{ users: Array<{ id: number; username: string; role: string; created_at: string; updated_at: string; last_active?: string | null; feed_allowance?: number; feed_subscription_status?: string; manual_feed_allowance?: number | null }> }> => {
    const response = await api.get('/api/auth/users');
    return response.data;
  },

  createUser: async (payload: { username: string; password: string; role: string }): Promise<{ user: { id: number; username: string; role: string; created_at: string; updated_at: string } }> => {
    const response = await api.post('/api/auth/users', payload);
    return response.data;
  },

  updateUser: async (username: string, payload: { password?: string; role?: string; manual_feed_allowance?: number | null }): Promise<{ status: string }> => {
    const response = await api.patch(`/api/auth/users/${username}`, payload);
    return response.data;
  },

  deleteUser: async (username: string): Promise<{ status: string }> => {
    const response = await api.delete(`/api/auth/users/${username}`);
    return response.data;
  },
};

export const landingApi = {
  getStatus: async (): Promise<LandingStatus> => {
    const response = await api.get('/api/landing/status');
    return response.data;
  },
};

export const discordApi = {
  getStatus: async (): Promise<{ enabled: boolean }> => {
    const response = await api.get('/api/auth/discord/status');
    return response.data;
  },

  getLoginUrl: async (): Promise<{ authorization_url: string }> => {
    const response = await api.get('/api/auth/discord/login');
    return response.data;
  },

  getConfig: async (): Promise<{
    config: {
      enabled: boolean;
      client_id: string | null;
      client_secret_preview: string | null;
      redirect_uri: string | null;
      guild_ids: string;
      allow_registration: boolean;
    };
    env_overrides: Record<string, { env_var: string; value?: string; is_secret?: boolean }>;
  }> => {
    const response = await api.get('/api/auth/discord/config');
    return response.data;
  },

  updateConfig: async (payload: {
    client_id?: string;
    client_secret?: string;
    redirect_uri?: string;
    guild_ids?: string;
    allow_registration?: boolean;
  }): Promise<{
    status: string;
    config: {
      enabled: boolean;
      client_id: string | null;
      client_secret_preview: string | null;
      redirect_uri: string | null;
      guild_ids: string;
      allow_registration: boolean;
    };
  }> => {
    const response = await api.put('/api/auth/discord/config', payload);
    return response.data;
  },
};

export const configApi = {
  getConfig: async (): Promise<ConfigResponse> => {
    const response = await api.get('/api/config');
    return response.data;
  },
  isConfigured: async (): Promise<{ configured: boolean }> => {
    const response = await api.get('/api/config/api_configured_check');
    return { configured: !!response.data?.configured };
  },
  updateConfig: async (payload: Partial<CombinedConfig>): Promise<CombinedConfig> => {
    const response = await api.put('/api/config', payload);
    return response.data;
  },
  testLLM: async (
    payload: Partial<{ llm: LLMConfig }>
  ): Promise<{ ok: boolean; message?: string; error?: string }> => {
    const response = await api.post('/api/config/test-llm', payload ?? {});
    return response.data;
  },
  testWhisper: async (
    payload: Partial<{ whisper: WhisperConfig }>
  ): Promise<{ ok: boolean; message?: string; error?: string }> => {
    const response = await api.post('/api/config/test-whisper', payload ?? {});
    return response.data;
  },
  testNotification: async (
    payload: Partial<{ notifications: { apprise_urls?: string[] } }>
  ): Promise<{ ok: boolean; message?: string; error?: string }> => {
    const response = await api.post('/api/config/test-notification', payload ?? {});
    return response.data;
  },
};

export const billingApi = {
  getSummary: async (): Promise<BillingSummary> => {
    const response = await api.get('/api/billing/summary');
    return response.data;
  },
  updateSubscription: async (
    amount: number,
    options?: { subscriptionId?: string | null }
  ): Promise<
    BillingSummary & {
      message?: string;
      checkout_url?: string;
      requires_stripe_checkout?: boolean;
    }
  > => {
    const response = await api.post('/api/billing/subscription', {
      amount,
      subscription_id: options?.subscriptionId,
    });
    return response.data;
  },
  createPortalSession: async (): Promise<{ url: string }> => {
    const response = await api.post('/api/billing/portal-session');
    return response.data;
  },
};

export const costsApi = {
  getCosts: async (year: number, month: number): Promise<CostSummary> => {
    const response = await api.get('/api/admin/costs', { params: { year, month } });
    return response.data;
  },
  getCalls: async (page: number = 1, perPage: number = 50): Promise<CallLog> => {
    const response = await api.get('/api/admin/costs/calls', { params: { page, per_page: perPage } });
    return response.data;
  },
  backfillTokenUsage: async (
    payload: { apply: boolean; limit?: number | null }
  ): Promise<TokenBackfillResult> => {
    const response = await api.post('/api/admin/costs/backfill-token-usage', payload);
    return response.data;
  },
  backfillEstimatedCost: async (
    payload: { apply: boolean; limit?: number | null }
  ): Promise<EstimatedCostBackfillResult> => {
    const response = await api.post('/api/admin/costs/backfill-estimated-cost', payload);
    return response.data;
  },
  cleanupCancelledFeeds: async (): Promise<{ removed: number }> => {
    const response = await api.post('/api/admin/costs/cleanup/cancelled-feeds');
    return response.data;
  },
  cleanupOrphanFeeds: async (): Promise<{ removed: number }> => {
    const response = await api.post('/api/admin/costs/cleanup/orphan-feeds');
    return response.data;
  },
};

export const wrappedApi = {
  getWrapped: async (params: { year?: number; user?: string }): Promise<WrappedSummary> => {
    const response = await api.get('/api/wrapped', { params });
    return response.data;
  },
};

export const jobsApi = {
  getActiveJobs: async (limit: number = 100): Promise<Job[]> => {
    const response = await api.get('/api/jobs/active', { params: { limit } });
    return response.data;
  },
  getAllJobs: async (limit: number = 200): Promise<Job[]> => {
    const response = await api.get('/api/jobs/all', { params: { limit } });
    return response.data;
  },
  getFailedJobs: async (limit: number = 50, offset: number = 0): Promise<FailedJobsResponse> => {
    const response = await api.get('/api/jobs/failed', { params: { limit, offset } });
    return response.data;
  },
  getFailedJobsCount: async (): Promise<{ count: number }> => {
    const response = await api.get('/api/jobs/failed/count');
    return response.data;
  },
  dismissJob: async (
    jobId: string
  ): Promise<{ status: string; job_id: string; already_dismissed?: boolean; message: string }> => {
    const response = await api.post(`/api/jobs/${encodeURIComponent(jobId)}/dismiss`);
    return response.data;
  },
  retryFailedJob: async (
    jobId: string
  ): Promise<{ status: string; job_id?: string | null; message?: string }> => {
    const response = await api.post(`/api/jobs/${encodeURIComponent(jobId)}/retry`);
    return response.data;
  },
  dismissAllFailedJobs: async (cutoff?: {
    before_at?: string | null;
    before_job_id?: string | null;
  }): Promise<{
    status: string;
    dismissed_count: number;
    message: string;
  }> => {
    const response = await api.post('/api/jobs/failed/dismiss-all', cutoff ?? {});
    return response.data;
  },
  retryAllFailedJobs: async (options?: {
    before_at?: string | null;
    before_job_id?: string | null;
    limit?: number;
  }): Promise<{
    status: string;
    retried_count: number;
    skipped_count: number;
    failed_count: number;
    could_not_start: { post_guid: string; reason: string }[];
    could_not_start_count: number;
    remaining_count: number;
    job_ids: string[];
    message: string;
  }> => {
    const response = await api.post('/api/jobs/failed/retry-all', options ?? {});
    return response.data;
  },
  cancelJob: async (jobId: string): Promise<{ status: string; job_id: string; message: string }> => {
    const response = await api.post(`/api/jobs/${jobId}/cancel`);
    return response.data;
  },
  cancelQueuedJobs: async (): Promise<{ status: string; cancelled_count: number; message: string }> => {
    const response = await api.post('/api/jobs/cancel-queued');
    return response.data;
  },
  getJobManagerStatus: async (): Promise<JobManagerStatus> => {
    const response = await api.get('/api/job-manager/status');
    return response.data;
  },
  getCleanupPreview: async (): Promise<CleanupPreview> => {
    const response = await api.get('/api/jobs/cleanup/preview');
    return response.data;
  },
  runCleanupJob: async (): Promise<CleanupRunResult> => {
    const response = await api.post('/api/jobs/cleanup/run');
    return response.data;
  }
};

export interface VoiceAppearance {
  voiceprint_id: number;
  post_id: number;
  post_guid: string;
  post_title: string;
  release_date: string | null;
  feed_id: number;
  feed_title: string;
  speaker_label: string;
  talk_seconds: number;
  match_score: number | null;
  match_status: string | null;
  source: string;
  model: string;
  space: string;
}

export interface VoiceIdentityEntry {
  id: number;
  name: string;
  created_at: string | null;
  appearance_count: number;
  feed_count: number;
  total_talk_seconds: number;
  appearances: VoiceAppearance[];
}

export interface VoiceFeedSummary {
  id: number;
  title: string;
  voice_count: number;
  appearance_count: number;
}

export interface VoicesCatalogueResponse {
  identities: VoiceIdentityEntry[];
  feeds: VoiceFeedSummary[];
  summary: {
    identity_count: number;
    review_count: number;
    held_count: number;
    unknown_group_count: number;
    unknown_voiceprint_count: number;
  };
}

export interface VoiceClip {
  post_id: number;
  post_guid: string;
  post_title: string;
  feed_title: string;
  speaker_label: string;
  original_start: number;
  original_end: number;
  processed_start: number;
  processed_end: number;
  duration_seconds: number;
  text: string;
  audio_url: string;
  audio_available: boolean;
}

export interface VoiceReviewCard {
  card_id: string;
  kind: 'review';
  voiceprint_ids: number[];
  suggested_identity_id: number | null;
  suggested_identity_name: string | null;
  match_score: number | null;
  space: string;
  episode_count: number;
  feed_count: number;
  appearances: VoiceAppearance[];
  clips: VoiceClip[] | null;
}

export interface VoiceHeldCard {
  card_id: string;
  kind: 'held';
  voiceprint_ids: number[];
  space: string;
  episode_count: number;
  feed_count: number;
  appearances: VoiceAppearance[];
  clips: VoiceClip[] | null;
}

export interface SamePostConflictVoiceprint extends VoiceAppearance {
  identity_name: string | null;
  requested: boolean;
}

export interface SamePostConflict {
  post_id: number;
  post_title: string;
  feed_title: string;
  release_date: string | null;
  voiceprints: SamePostConflictVoiceprint[];
}

/** The episodes a name would be given to twice, or null for any other error. */
export function samePostConflicts(err: unknown): SamePostConflict[] | null {
  if (
    axios.isAxiosError(err) &&
    err.response?.status === 409 &&
    err.response.data?.error === 'same_post_conflict' &&
    Array.isArray(err.response.data.conflicts)
  ) {
    return err.response.data.conflicts as SamePostConflict[];
  }
  return null;
}

export interface VoiceUnknownGroupCard {
  card_id: string;
  group_number: number;
  kind: 'unknown_group';
  voiceprint_ids: number[];
  space: string;
  episode_count: number;
  feed_count: number;
  appearances: VoiceAppearance[];
  clips: VoiceClip[] | null;
}

export interface VoicesReviewQueueResponse {
  summary: VoicesCatalogueResponse['summary'];
  review_cards: VoiceReviewCard[];
  held_cards?: VoiceHeldCard[];
  unknown_groups: VoiceUnknownGroupCard[];
  identities: Array<{ id: number; name: string }>;
  threshold: number;
}

export type VoiceQueueSection =
  | 'suggestions'
  | 'low_confidence'
  | 'held'
  | 'recurring'
  | 'guests'
  | 'short';

export type SuggestionSort = 'score' | 'newest';

export interface VoicesQueueSectionResponse {
  section: VoiceQueueSection;
  cards: Array<VoiceReviewCard | VoiceHeldCard | VoiceUnknownGroupCard>;
  counts: Record<VoiceQueueSection, number>;
  summary: VoicesCatalogueResponse['summary'];
  feeds: Array<{ id: number; title: string }>;
  identities: Array<{ id: number; name: string }>;
  threshold: number;
}

export interface UnmatchedEpisode {
  post_id: number;
  post_guid: string;
  title: string;
  feed_id: number;
  feed_title: string;
  reason: string;
}

export const voicesApi = {
  getBackfillStatus: async (): Promise<{
    running: boolean;
    total?: number;
    done: number;
    skipped: Record<string, number>;
    failed: number;
    current_post?: number | null;
    unmatched?: UnmatchedEpisode[];
  }> => {
    const response = await api.get('/api/voices/backfill');
    return response.data;
  },
  startBackfill: async (): Promise<{ started: boolean }> => {
    const response = await api.post('/api/voices/backfill');
    return response.data;
  },
  getCatalogue: async (params?: {
    feed_id?: number;
    identity_id?: number;
  }): Promise<VoicesCatalogueResponse> => {
    const response = await api.get('/api/voices', { params });
    return response.data;
  },
  getReviewQueue: async (params?: {
    limit?: number;
    offset?: number;
    threshold?: number;
  }): Promise<VoicesReviewQueueResponse> => {
    const response = await api.get('/api/voices/review-queue', { params });
    return response.data;
  },
  getReviewQueueSection: async (params: {
    section: VoiceQueueSection;
    limit?: number;
    offset?: number;
    feed_id?: number;
    sort?: SuggestionSort;
  }): Promise<VoicesQueueSectionResponse> => {
    const response = await api.get('/api/voices/review-queue', { params });
    return response.data;
  },
  assignIdentity: async (payload: {
    voiceprint_ids: number[];
    name: string;
    allow_same_post_ids?: number[];
  }): Promise<{
    identity_id: number;
    identity_name: string;
    updated: number;
    match_summary: { matched: number; auto: number; review: number; unknown: number };
  }> => {
    const response = await api.post('/api/voices/assign', payload);
    return response.data;
  },
  rejectSuggestion: async (payload: {
    voiceprint_ids: number[];
  }): Promise<{ updated: number }> => {
    const response = await api.post('/api/voices/reject', payload);
    return response.data;
  },
  holdVoiceprints: async (payload: {
    voiceprint_ids: number[];
  }): Promise<{ held: number }> => {
    const response = await api.post('/api/voices/hold', payload);
    return response.data;
  },
  runMatch: async (all: boolean = false): Promise<{
    matched: number;
    auto: number;
    review: number;
    unknown: number;
    updated: number;
  }> => {
    const response = await api.post('/api/voices/match', { all });
    return response.data;
  },
  getVoiceprintClips: async (
    voiceprintId: number
  ): Promise<{ voiceprint_id: number; clips: VoiceClip[] }> => {
    const response = await api.get(`/api/voices/voiceprints/${voiceprintId}/clips`);
    return response.data;
  },
  guessName: async (payload: {
    voiceprint_ids: number[];
  }): Promise<{
    name: string | null;
    confidence: 'high' | 'medium' | 'low';
    evidence: string;
    identity_id: number | null;
    agreeing: number;
    votes: Array<{
      episode: string;
      name: string | null;
      confidence: 'high' | 'medium' | 'low';
      evidence: string;
    }>;
  }> => {
    const response = await api.post('/api/voices/guess-name', payload);
    return response.data;
  },
  renameIdentity: async (
    identityId: number,
    name: string
  ): Promise<{ identity_id: number; name: string }> => {
    const response = await api.patch(`/api/voices/identities/${identityId}`, { name });
    return response.data;
  },
  mergeIdentities: async (payload: {
    source_identity_id: number;
    target_identity_id: number;
    allow_same_post_ids?: number[];
  }): Promise<{
    source_identity_id: number;
    target_identity_id: number;
    reassigned: number;
    match_summary: { matched: number; auto: number; review: number; unknown: number };
  }> => {
    const response = await api.post('/api/voices/identities/merge', payload);
    return response.data;
  },
};
