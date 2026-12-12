import axios, {
  AxiosError,
  type AxiosRequestConfig,
  type InternalAxiosRequestConfig,
} from 'axios';
import { useAuthStore } from '@/stores/authStore';
import { useChatStore } from '@/stores/chatStore';
import type { TokenResponse } from '@/types';

interface RetryableRequestConfig extends InternalAxiosRequestConfig {
  _retry?: boolean;
}

const AUTH_SKIP_REFRESH_PATHS = [
  '/api/auth/login',
  '/api/auth/register',
  '/api/auth/refresh',
  '/api/auth/logout',
];

export const apiClient = axios.create({
  baseURL: '',
  timeout: 30_000,
  headers: {
    'Content-Type': 'application/json',
  },
});

/**
 * Single-flight 401 token refresh lock.
 * Concurrent 401 responses share ONE in-flight POST /api/auth/refresh Promise so
 * rotating refresh tokens never collide and cause spurious logouts.
 */
let inflightRefreshPromise: Promise<string> | null = null;

function redirectToLogin(): void {
  useAuthStore.getState().clearAuth();
  useChatStore.getState().resetChatState();
  if (typeof window !== 'undefined' && window.location.pathname !== '/login') {
    window.location.assign('/login');
  }
}

export async function refreshAccessTokenSingleFlight(): Promise<string> {
  if (inflightRefreshPromise) {
    return inflightRefreshPromise;
  }

  const refreshToken = useAuthStore.getState().refreshToken;
  if (!refreshToken) {
    redirectToLogin();
    return Promise.reject(new Error('No refresh token available'));
  }

  inflightRefreshPromise = axios
    .post<TokenResponse>(
      '/api/auth/refresh',
      { refresh_token: refreshToken },
      {
        headers: { 'Content-Type': 'application/json' },
        timeout: 15_000,
      },
    )
    .then((res) => {
      const data = res.data;
      useAuthStore.getState().setAuth({
        accessToken: data.access_token,
        refreshToken: data.refresh_token,
        user: data.user,
      });
      return data.access_token;
    })
    .catch((err) => {
      redirectToLogin();
      throw err;
    })
    .finally(() => {
      inflightRefreshPromise = null;
    });

  return inflightRefreshPromise;
}

apiClient.interceptors.request.use((config: InternalAxiosRequestConfig) => {
  const token = useAuthStore.getState().accessToken;
  if (token) {
    config.headers.set('Authorization', `Bearer ${token}`);
  }
  return config;
});

apiClient.interceptors.response.use(
  (response) => response,
  async (error: AxiosError) => {
    const originalRequest = error.config as RetryableRequestConfig | undefined;
    const status = error.response?.status;
    const requestUrl = originalRequest?.url ?? '';

    const shouldSkipRefresh = AUTH_SKIP_REFRESH_PATHS.some((path) =>
      requestUrl.includes(path),
    );

    if (
      status === 401 &&
      originalRequest &&
      !originalRequest._retry &&
      !shouldSkipRefresh
    ) {
      originalRequest._retry = true;
      try {
        const newAccessToken = await refreshAccessTokenSingleFlight();
        originalRequest.headers.set('Authorization', `Bearer ${newAccessToken}`);
        return apiClient(originalRequest as AxiosRequestConfig);
      } catch (refreshErr) {
        return Promise.reject(refreshErr);
      }
    }

    return Promise.reject(error);
  },
);

export function extractErrorMessage(
  error: unknown,
  fallback = '请求失败，请稍后重试',
): string {
  if (axios.isAxiosError(error)) {
    const data = error.response?.data as
      | { detail?: string | Array<{ msg?: string }>; message?: string }
      | undefined;
    if (typeof data?.detail === 'string' && data.detail.trim()) {
      return data.detail;
    }
    if (Array.isArray(data?.detail) && data.detail.length > 0) {
      return data.detail.map((item) => item.msg ?? '').filter(Boolean).join('; ') || fallback;
    }
    if (typeof data?.message === 'string' && data.message.trim()) {
      return data.message;
    }
    if (error.message) {
      return error.message;
    }
  }
  if (error instanceof Error && error.message) {
    return error.message;
  }
  return fallback;
}
