import { useEffect, useRef, useState } from 'react';
import { fetchEventSource } from '@microsoft/fetch-event-source';
import { refreshAccessTokenSingleFlight } from '@/api/client';
import { useAuthStore } from '@/stores/authStore';

export type StreamConnectionState = 'disconnected' | 'connected' | 'reconnecting';

export interface ReportStreamEvent {
  type: string;
  section_id?: number;
  status?: string;
  title?: string;
  error?: string;
  payload?: Record<string, unknown>;
}

export function useReportStream(
  reportId: string | undefined,
  active: boolean,
  onEvent: (event: ReportStreamEvent) => void,
): {
  connectionState: StreamConnectionState;
  connected: boolean;
  reconnecting: boolean;
} {
  const [connectionState, setConnectionState] =
    useState<StreamConnectionState>('disconnected');
  const lastEventIdRef = useRef<string | null>(null);
  const onEventRef = useRef(onEvent);
  onEventRef.current = onEvent;

  useEffect(() => {
    if (!reportId || !active) {
      setConnectionState('disconnected');
      return;
    }

    const controller = new AbortController();
    let retries = 0;
    let finished = false;

    const run = async () => {
      const token = useAuthStore.getState().accessToken;
      const headers: Record<string, string> = {
        Accept: 'text/event-stream',
      };
      if (token) headers.Authorization = `Bearer ${token}`;
      if (lastEventIdRef.current) headers['Last-Event-ID'] = lastEventIdRef.current;

      await fetchEventSource(`/api/reports/${reportId}/events`, {
        method: 'GET',
        headers,
        signal: controller.signal,
        openWhenHidden: true,
        async onopen(res) {
          if (res.ok) {
            retries = 0;
            setConnectionState('connected');
            return;
          }
          if (res.status === 401) {
            const freshToken = await refreshAccessTokenSingleFlight();
            headers.Authorization = `Bearer ${freshToken}`;
            throw new Error('Retry after token refresh');
          }
          throw new Error(`HTTP ${res.status}`);
        },
        onmessage(ev) {
          if (ev.id) {
            lastEventIdRef.current = ev.id;
            headers['Last-Event-ID'] = ev.id;
          }
          if (!ev.data?.trim()) return;
          try {
            const parsed = JSON.parse(ev.data) as Record<string, unknown>;
            const payload =
              parsed.payload && typeof parsed.payload === 'object'
                ? (parsed.payload as Record<string, unknown>)
                : parsed;
            const type = ev.event || String(parsed.type ?? 'update');
            onEventRef.current({
              type,
              section_id:
                typeof payload.section_id === 'number'
                  ? payload.section_id
                  : undefined,
              status: typeof payload.status === 'string' ? payload.status : undefined,
              title: typeof payload.title === 'string' ? payload.title : undefined,
              error: typeof payload.error === 'string' ? payload.error : undefined,
              payload,
            });
            if (type === 'report_finished' || type === 'report_failed') {
              finished = true;
              setConnectionState('disconnected');
              controller.abort();
            }
          } catch {
            // Ignore non-JSON heartbeat
          }
        },
        onclose() {
          if (!finished && !controller.signal.aborted) {
            throw new Error('Closed unexpectedly');
          }
        },
        onerror(err) {
          if (finished || controller.signal.aborted) {
            throw err;
          }
          retries += 1;
          if (retries > 5) {
            setConnectionState('disconnected');
            throw err;
          }
          setConnectionState('reconnecting');
          return Math.min(1500 * retries, 6000);
        },
      });
    };

    void run().catch(() => {
      // handled in onerror
    });

    return () => {
      controller.abort();
      setConnectionState('disconnected');
    };
  }, [reportId, active]);

  return {
    connectionState,
    connected: connectionState === 'connected',
    reconnecting: connectionState === 'reconnecting',
  };
}
