import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { useQueryClient } from '@tanstack/react-query';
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
}

export function AuthProvider({ children }: { children: ReactNode }) {
  const [state, setState] = useState<InternalState>({
    status: 'loading',
    requireAuth: false,
    user: null,
    landingPageEnabled: false,
    showDiscordIntegration: true,
    showReportIssueButton: true,
  });
  const queryClient = useQueryClient();
  const userIdRef = useRef<number | null>(null);

  // Cached responses belong to the account that fetched them.
  const clearCacheForUser = useCallback(
    (user: AuthUser | null) => {
      userIdRef.current = user?.id ?? null;
      queryClient.clear();
    },
    [queryClient],
  );

  const bootstrapAuth = useCallback(async () => {
    try {
      const statusResponse = await authApi.getStatus();
      const requireAuth = Boolean(statusResponse.require_auth);
      const landingPageEnabled = Boolean(statusResponse.landing_page_enabled);
      const showDiscordIntegration =
        statusResponse.show_discord_integration !== false;
      const showReportIssueButton =
        statusResponse.show_report_issue_button !== false;

      if (!requireAuth) {
        setState({
          status: 'ready',
          requireAuth: false,
          user: null,
          landingPageEnabled,
          showDiscordIntegration,
          showReportIssueButton,
        });
        return;
      }

      try {
        const me = await authApi.getCurrentUser();
        userIdRef.current = me.user.id;
        setState({
          status: 'ready',
          requireAuth: true,
          user: me.user,
          landingPageEnabled,
          showDiscordIntegration,
          showReportIssueButton,
        });
      } catch {
        setState({
          status: 'ready',
          requireAuth: true,
          user: null,
          landingPageEnabled,
          showDiscordIntegration,
          showReportIssueButton,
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
    clearCacheForUser(response.user);
    setState((prev) => ({
      status: 'ready',
      requireAuth: true,
      user: response.user,
      landingPageEnabled: prev.landingPageEnabled,
      showDiscordIntegration: prev.showDiscordIntegration,
      showReportIssueButton: prev.showReportIssueButton,
    }));
  }, [clearCacheForUser]);

  const logout = useCallback(() => {
    void authApi.logout().catch((error) => {
      console.warn('Failed to log out cleanly', error);
    });
    clearCacheForUser(null);
    setState((prev) => ({
      status: 'ready',
      requireAuth: prev.requireAuth,
      user: prev.requireAuth ? null : prev.user,
      landingPageEnabled: prev.landingPageEnabled,
      showDiscordIntegration: prev.showDiscordIntegration,
      showReportIssueButton: prev.showReportIssueButton,
    }));
  }, [clearCacheForUser]);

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
      if (me.user.id !== userIdRef.current) clearCacheForUser(me.user);
      setState((prev) => ({
        ...prev,
        user: me.user,
      }));
    } catch (error) {
      console.warn('Session expired while refreshing user', error);
      clearCacheForUser(null);
      setState((prev) => ({
        ...prev,
        user: null,
      }));
    }
  }, [clearCacheForUser, state.requireAuth]);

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
