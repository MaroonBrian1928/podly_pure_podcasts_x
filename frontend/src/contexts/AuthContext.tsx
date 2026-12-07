import { createContext, useCallback, useContext, useEffect, useMemo, useState } from 'react';
import type { ReactNode } from 'react';
import { authApi } from '../services/api';
import type { AuthUser } from '../types';

type AuthStatus = 'loading' | 'ready';

interface AuthContextValue {
  status: AuthStatus;
  requireAuth: boolean;
  isAuthenticated: boolean;
  user: AuthUser | null;
  landingPageEnabled: boolean;
  showDiscordIntegration: boolean;
  showReportIssueButton: boolean;
  originalAudioRetentionDays: number;
  login: (username: string, password: string) => Promise<void>;
  logout: () => void;
  changePassword: (currentPassword: string, newPassword: string) => Promise<void>;
  refreshUser: () => Promise<void>;
}

const AuthContext = createContext<AuthContextValue | undefined>(undefined);

interface InternalState {
  status: AuthStatus;
  requireAuth: boolean;
  user: AuthUser | null;
  landingPageEnabled: boolean;
  showDiscordIntegration: boolean;
  showReportIssueButton: boolean;
  originalAudioRetentionDays: number;
}

export function AuthProvider({ children }: { children: ReactNode }) {
  const [state, setState] = useState<InternalState>({
    status: 'loading',
    requireAuth: false,
    user: null,
    landingPageEnabled: false,
    showDiscordIntegration: true,
    showReportIssueButton: true,
    originalAudioRetentionDays: 0,
  });

  const bootstrapAuth = useCallback(async () => {
    try {
      const statusResponse = await authApi.getStatus();
      const requireAuth = Boolean(statusResponse.require_auth);
      const landingPageEnabled = Boolean(statusResponse.landing_page_enabled);
      const showDiscordIntegration =
        statusResponse.show_discord_integration !== false;
      const showReportIssueButton =
        statusResponse.show_report_issue_button !== false;
      const originalAudioRetentionDays = Math.max(
        0,
        Number(statusResponse.original_audio_retention_days ?? 0) || 0,
      );

      if (!requireAuth) {
        setState({
          status: 'ready',
          requireAuth: false,
          user: null,
          landingPageEnabled,
          showDiscordIntegration,
          showReportIssueButton,
          originalAudioRetentionDays,
        });
        return;
      }

      try {
        const me = await authApi.getCurrentUser();
        setState({
          status: 'ready',
          requireAuth: true,
          user: me.user,
          landingPageEnabled,
          showDiscordIntegration,
          showReportIssueButton,
          originalAudioRetentionDays,
        });
      } catch {
        setState({
          status: 'ready',
          requireAuth: true,
          user: null,
          landingPageEnabled,
          showDiscordIntegration,
          showReportIssueButton,
          originalAudioRetentionDays,
        });
      }
    } catch (error) {
      console.error('Failed to initialize auth state', error);
      setState({
        status: 'ready',
        requireAuth: false,
        user: null,
        landingPageEnabled: false,
        showDiscordIntegration: true,
        showReportIssueButton: true,
        originalAudioRetentionDays: 0,
      });
    }
  }, []);

  useEffect(() => {
    void bootstrapAuth();
  }, [bootstrapAuth]);

  const login = useCallback(async (username: string, password: string) => {
    const trimmedUsername = username.trim();
    if (!trimmedUsername) {
      throw new Error('Username is required.');
    }

    const response = await authApi.login(trimmedUsername, password);
    setState((prev) => ({
      status: 'ready',
      requireAuth: true,
      user: response.user,
      landingPageEnabled: prev.landingPageEnabled,
      showDiscordIntegration: prev.showDiscordIntegration,
      showReportIssueButton: prev.showReportIssueButton,
      originalAudioRetentionDays: prev.originalAudioRetentionDays,
    }));
  }, []);

  const logout = useCallback(() => {
    void authApi.logout().catch((error) => {
      console.warn('Failed to log out cleanly', error);
    });
    setState((prev) => ({
      status: 'ready',
      requireAuth: prev.requireAuth,
      user: prev.requireAuth ? null : prev.user,
      landingPageEnabled: prev.landingPageEnabled,
      showDiscordIntegration: prev.showDiscordIntegration,
      showReportIssueButton: prev.showReportIssueButton,
      originalAudioRetentionDays: prev.originalAudioRetentionDays,
    }));
  }, []);

  const changePassword = useCallback(
    async (currentPassword: string, newPassword: string) => {
      await authApi.changePassword({
        current_password: currentPassword,
        new_password: newPassword,
      });
    },
    [],
  );

  const refreshUser = useCallback(async () => {
    if (!state.requireAuth) {
      return;
    }
    try {
      const me = await authApi.getCurrentUser();
      setState((prev) => ({
        ...prev,
        user: me.user,
      }));
    } catch (error) {
      console.warn('Session expired while refreshing user', error);
      setState((prev) => ({
        ...prev,
        user: null,
      }));
    }
  }, [state.requireAuth]);

  const value = useMemo<AuthContextValue>(() => {
    const isAuthenticated = !state.requireAuth || Boolean(state.user);
    return {
      status: state.status,
      requireAuth: state.requireAuth,
      isAuthenticated,
      user: state.user,
      landingPageEnabled: state.landingPageEnabled,
      showDiscordIntegration: state.showDiscordIntegration,
      showReportIssueButton: state.showReportIssueButton,
      originalAudioRetentionDays: state.originalAudioRetentionDays,
      login,
      logout,
      changePassword,
      refreshUser,
    };
  }, [
    changePassword,
    login,
    logout,
    refreshUser,
    state.landingPageEnabled,
    state.originalAudioRetentionDays,
    state.requireAuth,
    state.showDiscordIntegration,
    state.showReportIssueButton,
    state.status,
    state.user,
  ]);

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export const useAuth = (): AuthContextValue => {
  const context = useContext(AuthContext);
  if (!context) {
    throw new Error('useAuth must be used within an AuthProvider');
  }
  return context;
};
