import { useCallback, useEffect, useReducer, useRef } from 'react';
import { fetchEventSource } from '@microsoft/fetch-event-source';
import { refreshAccessTokenSingleFlight } from '@/api/client';
import { getRunApi } from '@/api/endpoints';
import { useAuthStore } from '@/stores/authStore';
import type {
  AgentRun,
  ChartItem,
  ClarificationPayload,
  DatasetHandle,
  EvidenceItem,
  RunEventEnvelope,
  RunStatus,
  SqlRetryItem,
  SqlToolCallItem,
  ThoughtStepItem,
} from '@/types';

const NODE_LABELS: Record<string, string> = {
  rewrite: '多轮语境改写',
  route: '意图识别路由',
  retrieve_knowledge: '检索指标、值链接与范例',
  analyst: '规划分析与生成查询',
  tools: '执行查询与诊断工具',
  synthesize: '汇总洞察与生成结论',
  force_answer: '基于已有证据快速作答',
  direct_reply: '生成直接回复',
  create_report_card: '创建异步经营研报',
  monitor_draft_card: '生成监控规则草稿',
};

export type RunConnectionState = 'disconnected' | 'connected' | 'reconnecting';

export interface RunStreamState {
  runId: string | null;
  status: RunStatus | 'idle';
  route: string | null;
  steps: ThoughtStepItem[];
  toolCalls: SqlToolCallItem[];
  sqlRetries: SqlRetryItem[];
  datasets: DatasetHandle[];
  charts: ChartItem[];
  evidences: EvidenceItem[];
  clarification: ClarificationPayload | null;
  content: string;
  finalMessageId: number | null;
  error: string | null;
  connectionState: RunConnectionState;
  reconnecting: boolean;
  isStreaming: boolean;
  lastSeq: number;
  usage: {
    tokens_in?: number;
    tokens_out?: number;
    cost?: number | string;
    latency_ms?: number | null;
    first_token_ms?: number | null;
  } | null;
}

const INITIAL_STATE: RunStreamState = {
  runId: null,
  status: 'idle',
  route: null,
  steps: [],
  toolCalls: [],
  sqlRetries: [],
  datasets: [],
  charts: [],
  evidences: [],
  clarification: null,
  content: '',
  finalMessageId: null,
  error: null,
  connectionState: 'disconnected',
  reconnecting: false,
  isStreaming: false,
  lastSeq: 0,
  usage: null,
};

type Action =
  | { type: 'RESET'; runId: string | null }
  | { type: 'HYDRATE_RUN'; run: AgentRun }
  | { type: 'SET_STREAMING'; value: boolean }
  | { type: 'SET_CONNECTION_STATE'; value: RunConnectionState }
  | { type: 'CLEAR_CLARIFICATION' }
  | { type: 'STREAM_ERROR'; message: string }
  | { type: 'SSE_EVENT'; eventType: string; envelope: RunEventEnvelope };

function asRecord(val: unknown): Record<string, unknown> {
  return val && typeof val === 'object' ? (val as Record<string, unknown>) : {};
}

function normalizeDataset(payload: Record<string, unknown>): DatasetHandle | null {
  const candidates = [
    asRecord(payload.result),
    asRecord(payload.dataset),
    payload,
  ];
  const dsObj = candidates.find(
    (c) => typeof (c.dataset_id ?? c.id) === 'string' && Boolean(c.dataset_id ?? c.id) &&
      (Array.isArray(c.columns) || Array.isArray(c.preview_rows) || typeof c.row_count === 'number'),
  );
  if (!dsObj) return null;
  const id = String(dsObj.dataset_id ?? dsObj.id);
  const previewRows = Array.isArray(dsObj.preview_rows)
    ? (dsObj.preview_rows as Record<string, unknown>[])
    : [];
  const columns = Array.isArray(dsObj.columns)
    ? (dsObj.columns as string[])
    : previewRows.length > 0
      ? Object.keys(previewRows[0])
      : [];
  return {
    dataset_id: id,
    row_count: Number(dsObj.row_count ?? previewRows.length),
    columns,
    dtypes: dsObj.dtypes as Record<string, string> | undefined,
    preview_rows: previewRows,
    truncated: Boolean(dsObj.truncated),
    sql: typeof dsObj.sql === 'string' ? dsObj.sql : undefined,
  };
}

function normalizeEvidences(payload: Record<string, unknown>): EvidenceItem[] {
  const contentObj = asRecord(payload.content);
  const nestedQuotes = Array.isArray(contentObj.quotes)
    ? contentObj.quotes
    : Array.isArray(payload.quotes)
      ? payload.quotes
      : null;

  const rawList = nestedQuotes
    ? nestedQuotes
    : Array.isArray(payload.evidences)
      ? payload.evidences
      : Array.isArray(payload.items)
        ? payload.items
        : [payload];

  const mapped: EvidenceItem[] = rawList
    .filter((item) => item && typeof item === 'object')
    .map((item) => {
      const r = item as Record<string, unknown>;
      return {
        id: typeof r.id === 'string' ? r.id : undefined,
        kind:
          typeof r.kind === 'string'
            ? r.kind
            : r.comment_pt || r.comment_zh
              ? 'review'
              : 'sql',
        title: typeof r.title === 'string' ? r.title : undefined,
        review_id: typeof r.review_id === 'string' ? r.review_id : undefined,
        order_id: typeof r.order_id === 'string' ? r.order_id : undefined,
        score: typeof r.score === 'number' ? r.score : undefined,
        category_cn: typeof r.category_cn === 'string' ? r.category_cn : undefined,
        customer_state: typeof r.customer_state === 'string' ? r.customer_state : undefined,
        comment_pt:
          typeof r.comment_pt === 'string'
            ? r.comment_pt
            : typeof r.original === 'string'
              ? r.original
              : undefined,
        comment_zh:
          typeof r.comment_zh === 'string'
            ? r.comment_zh
            : typeof r.translation === 'string'
              ? r.translation
              : undefined,
        comment_title: typeof r.comment_title === 'string' ? r.comment_title : undefined,
        topics: Array.isArray(r.topics) ? (r.topics as string[]) : undefined,
        sentiment: typeof r.sentiment === 'string' ? r.sentiment : undefined,
        sql: typeof r.sql === 'string' ? r.sql : undefined,
        description:
          typeof r.description === 'string'
            ? r.description
            : typeof r.title === 'string'
              ? r.title
              : undefined,
      };
    })
    .filter((ev) => Boolean(ev.comment_pt || ev.comment_zh || ev.sql || ev.description));

  return mapped;
}

function reducer(state: RunStreamState, action: Action): RunStreamState {
  switch (action.type) {
    case 'RESET':
      return {
        ...INITIAL_STATE,
        runId: action.runId,
        status: action.runId ? 'queued' : 'idle',
      };

    case 'HYDRATE_RUN': {
      const { run } = action;
      return {
        ...state,
        runId: run.id,
        status: run.status,
        route: run.route ?? state.route,
        error: run.error ?? state.error,
        usage: {
          tokens_in: run.tokens_in,
          tokens_out: run.tokens_out,
          cost: run.cost,
          latency_ms: run.latency_ms,
          first_token_ms: run.first_token_ms,
        },
      };
    }

    case 'SET_STREAMING':
      return {
        ...state,
        isStreaming: action.value,
        connectionState: action.value ? state.connectionState : 'disconnected',
        reconnecting: action.value ? state.reconnecting : false,
      };

    case 'SET_CONNECTION_STATE':
      return {
        ...state,
        connectionState: action.value,
        reconnecting: action.value === 'reconnecting',
      };

    case 'CLEAR_CLARIFICATION':
      return {
        ...state,
        clarification: null,
        status: 'running',
        error: null,
      };

    case 'STREAM_ERROR':
      return {
        ...state,
        error: action.message,
        isStreaming: false,
        connectionState: 'disconnected',
        reconnecting: false,
      };

    case 'SSE_EVENT': {
      const { eventType, envelope } = action;
      const seq = Number(envelope.seq ?? 0);
      // Monotonic seq deduplication (ignore already-processed positive seqs)
      if (seq > 0 && seq <= state.lastSeq) {
        return state;
      }

      const nextSeq = seq > state.lastSeq ? seq : state.lastSeq;
      const payload = asRecord(envelope.payload);
      const node = String(envelope.node ?? payload.node ?? '');

      switch (eventType) {
        case 'run_started': {
          const route = typeof payload.route === 'string' ? payload.route : state.route;
          return {
            ...state,
            lastSeq: nextSeq,
            status: 'running',
            route,
            connectionState: 'connected',
            reconnecting: false,
          };
        }

        case 'node_started': {
          const stepKey = `${node || 'step'}-${seq}`;
          const label = NODE_LABELS[node] ?? (node || '分析步骤');
          const desc =
            typeof payload.rewritten_query === 'string'
              ? `改写：${payload.rewritten_query}`
              : typeof payload.detail === 'string'
                ? payload.detail
                : undefined;
          // Mark any previous running step with the same node as done or update in place
          const existingIdx = state.steps.findIndex(
            (s) => s.node === node && s.status === 'running',
          );
          const steps = [...state.steps];
          if (existingIdx >= 0) {
            steps[existingIdx] = {
              ...steps[existingIdx],
              description: desc ?? steps[existingIdx].description,
            };
          } else {
            steps.push({
              key: stepKey,
              node: node || 'step',
              title: label,
              status: 'running',
              description: desc,
              seq,
            });
          }
          return { ...state, lastSeq: nextSeq, status: 'running', steps };
        }

        case 'node_finished': {
          const durationMs =
            typeof payload.duration_ms === 'number'
              ? payload.duration_ms
              : typeof payload.latency_ms === 'number'
                ? payload.latency_ms
                : undefined;
          const route = typeof payload.route === 'string' ? payload.route : state.route;
          const desc =
            typeof payload.rewritten_query === 'string'
              ? `改写：${payload.rewritten_query}`
              : typeof payload.summary === 'string'
                ? payload.summary
                : typeof payload.route === 'string'
                  ? `路由结果：${payload.route}`
                  : undefined;

          const steps = [...state.steps];
          const idx = [...steps]
            .reverse()
            .findIndex((s) => s.node === node && s.status === 'running');
          if (idx >= 0) {
            const realIdx = steps.length - 1 - idx;
            steps[realIdx] = {
              ...steps[realIdx],
              status: 'done',
              durationMs,
              description: desc ?? steps[realIdx].description,
            };
          } else if (node) {
            steps.push({
              key: `${node}-${seq}`,
              node,
              title: NODE_LABELS[node] ?? node,
              status: 'done',
              durationMs,
              description: desc,
              seq,
            });
          }
          return { ...state, lastSeq: nextSeq, route, steps };
        }

        case 'tool_call': {
          const tool = String(payload.tool ?? payload.name ?? 'tool');
          const args = asRecord(payload.args ?? payload.arguments);
          const sql =
            typeof args.sql === 'string'
              ? args.sql
              : typeof payload.sql === 'string'
                ? payload.sql
                : undefined;
          const dsl =
            args.dsl && typeof args.dsl === 'object'
              ? (args.dsl as Record<string, unknown>)
              : tool === 'query_metric'
                ? args
                : undefined;
          const channel = tool === 'query_metric' ? 'dsl' : sql ? 'sql' : tool;
          const nextCalls: SqlToolCallItem[] = [
            ...state.toolCalls,
            { seq, tool, args, sql, dsl, channel },
          ];
          return { ...state, lastSeq: nextSeq, toolCalls: nextCalls };
        }

        case 'sql_retry': {
          const attempt = Number(payload.attempt ?? state.sqlRetries.length + 1);
          const errMsg = String(payload.error ?? payload.reason ?? 'SQL 校验/执行失败，正在自愈重试');
          return {
            ...state,
            lastSeq: nextSeq,
            sqlRetries: [...state.sqlRetries, { seq, attempt, error: errMsg }],
          };
        }

        case 'tool_result': {
          const datasets = [...state.datasets];
          const ds = normalizeDataset(payload);
          if (ds && !datasets.some((d) => d.dataset_id === ds.dataset_id)) {
            datasets.push(ds);
          }
          // Attach compiled SQL back to latest query_metric call if available
          const toolCalls = [...state.toolCalls];
          if (ds?.sql && toolCalls.length > 0) {
            const lastCall = toolCalls[toolCalls.length - 1];
            if (!lastCall.sql) {
              toolCalls[toolCalls.length - 1] = { ...lastCall, sql: ds.sql };
            }
          }
          // Also capture inline chart or review evidences if embedded in tool_result
          const resultObj = asRecord(payload.result ?? payload);
          const charts = [...state.charts];
          if (resultObj.option && typeof resultObj.option === 'object') {
            const chartId = String(resultObj.chart_id ?? `chart-${seq}`);
            if (!charts.some((c) => c.chart_id === chartId)) {
              charts.push({
                chart_id: chartId,
                title: typeof resultObj.title === 'string' ? resultObj.title : undefined,
                chart_type:
                  typeof resultObj.chart_type === 'string' ? resultObj.chart_type : undefined,
                option: resultObj.option as Record<string, unknown>,
              });
            }
          }
          const evidences = [...state.evidences];
          if (Array.isArray(resultObj.quotes)) {
            evidences.push(...normalizeEvidences(resultObj));
          }
          return {
            ...state,
            lastSeq: nextSeq,
            datasets,
            toolCalls,
            charts,
            evidences,
          };
        }

        case 'chart': {
          const option = asRecord(payload.option);
          const chartId = String(payload.chart_id ?? `chart-${seq}`);
          if (Object.keys(option).length === 0) {
            return { ...state, lastSeq: nextSeq };
          }
          const exists = state.charts.some((c) => c.chart_id === chartId);
          return {
            ...state,
            lastSeq: nextSeq,
            charts: exists
              ? state.charts
              : [
                  ...state.charts,
                  {
                    chart_id: chartId,
                    title: typeof payload.title === 'string' ? payload.title : undefined,
                    chart_type:
                      typeof payload.chart_type === 'string'
                        ? payload.chart_type
                        : undefined,
                    option,
                  },
                ],
          };
        }

        case 'evidence': {
          const items = normalizeEvidences(payload);
          return {
            ...state,
            lastSeq: nextSeq,
            evidences: [...state.evidences, ...items],
          };
        }

        case 'clarification_required': {
          const question = String(payload.question ?? '请补充说明您的查询需求：');
          const options = Array.isArray(payload.options)
            ? payload.options.map((o) => String(o))
            : [];
          return {
            ...state,
            lastSeq: nextSeq,
            status: 'waiting_input',
            isStreaming: false,
            connectionState: 'disconnected',
            reconnecting: false,
            clarification: { question, options },
            steps: state.steps.map((s) =>
              s.status === 'running' ? { ...s, status: 'done' } : s,
            ),
          };
        }

        case 'token': {
          const delta =
            typeof payload.delta === 'string'
              ? payload.delta
              : typeof payload.content === 'string'
                ? payload.content
                : typeof payload.text === 'string'
                  ? payload.text
                  : '';
          return {
            ...state,
            lastSeq: nextSeq,
            content: state.content + delta,
          };
        }

        case 'final': {
          const messageId =
            typeof payload.message_id === 'number'
              ? payload.message_id
              : state.finalMessageId;
          const fullContent =
            !state.content && typeof payload.content === 'string'
              ? payload.content
              : state.content;
          return {
            ...state,
            lastSeq: nextSeq,
            content: fullContent,
            finalMessageId: messageId,
          };
        }

        case 'error': {
          const errText = String(
            payload.error ?? payload.detail ?? payload.message ?? '运行异常',
          );
          return {
            ...state,
            lastSeq: nextSeq,
            status: 'failed',
            error: errText,
            isStreaming: false,
            connectionState: 'disconnected',
            reconnecting: false,
            steps: state.steps.map((s) =>
              s.status === 'running' ? { ...s, status: 'error' } : s,
            ),
          };
        }

        case 'run_finished': {
          const finalStatus = (
            typeof payload.status === 'string' ? payload.status : 'succeeded'
          ) as RunStatus;
          return {
            ...state,
            lastSeq: nextSeq,
            status: finalStatus,
            isStreaming: false,
            connectionState: 'disconnected',
            reconnecting: false,
            steps: state.steps.map((s) =>
              s.status === 'running'
                ? { ...s, status: finalStatus === 'failed' ? 'error' : 'done' }
                : s,
            ),
            usage: {
              tokens_in:
                typeof payload.tokens_in === 'number'
                  ? payload.tokens_in
                  : state.usage?.tokens_in,
              tokens_out:
                typeof payload.tokens_out === 'number'
                  ? payload.tokens_out
                  : state.usage?.tokens_out,
              cost:
                payload.cost !== undefined
                  ? (payload.cost as number | string)
                  : state.usage?.cost,
              latency_ms:
                typeof payload.latency_ms === 'number'
                  ? payload.latency_ms
                  : state.usage?.latency_ms,
              first_token_ms:
                typeof payload.first_token_ms === 'number'
                  ? payload.first_token_ms
                  : state.usage?.first_token_ms,
            },
          };
        }

        default:
          return { ...state, lastSeq: nextSeq };
      }
    }

    default:
      return state;
  }
}

class FatalStreamError extends Error {}
class RetryableStreamError extends Error {}

export interface UseRunStreamOptions {
  onFinished?: (runId: string, status: RunStatus) => void;
}

export function useRunStream(
  runId: string | null,
  options?: UseRunStreamOptions,
): {
  state: RunStreamState;
  reconnect: () => void;
  clearClarificationAndResumeStream: () => void;
  reset: () => void;
} {
  const [state, dispatch] = useReducer(reducer, INITIAL_STATE);
  const lastEventIdRef = useRef<string | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const onFinishedRef = useRef(options?.onFinished);
  onFinishedRef.current = options?.onFinished;

  const connectCounterRef = useRef(0);

  const startStream = useCallback(
    async (targetRunId: string, resetState: boolean) => {
      abortRef.current?.abort();
      const controller = new AbortController();
      abortRef.current = controller;

      if (resetState) {
        lastEventIdRef.current = null;
        dispatch({ type: 'RESET', runId: targetRunId });
      }

      // 1. Refresh-resume: first fetch GET /api/runs/{id} to hydrate status & usage
      try {
        const runInfo = await getRunApi(targetRunId);
        if (controller.signal.aborted) return;
        dispatch({ type: 'HYDRATE_RUN', run: runInfo });
      } catch {
        // Run might still be freshly queued; proceed to attach SSE
      }

      if (controller.signal.aborted) return;
      dispatch({ type: 'SET_STREAMING', value: true });

      let retryAttempts = 0;
      const maxRetries = 6;
      let streamClosedNormally = false;

      const openConnection = async () => {
        const token = useAuthStore.getState().accessToken;
        const headers: Record<string, string> = {
          Accept: 'text/event-stream',
        };
        if (token) {
          headers.Authorization = `Bearer ${token}`;
        }
        if (lastEventIdRef.current) {
          headers['Last-Event-ID'] = lastEventIdRef.current;
        }

        await fetchEventSource(`/api/runs/${targetRunId}/events`, {
          method: 'GET',
          headers,
          signal: controller.signal,
          openWhenHidden: true,
          async onopen(response) {
            if (response.ok) {
              retryAttempts = 0;
              dispatch({ type: 'SET_CONNECTION_STATE', value: 'connected' });
              return;
            }
            if (response.status === 401) {
              try {
                const freshToken = await refreshAccessTokenSingleFlight();
                headers.Authorization = `Bearer ${freshToken}`;
                throw new RetryableStreamError('Token refreshed, reconnecting SSE');
              } catch {
                throw new FatalStreamError('登录状态已过期，请重新登录');
              }
            }
            if (response.status >= 400 && response.status < 500) {
              throw new FatalStreamError(`事件流请求失败 (HTTP ${response.status})`);
            }
            throw new RetryableStreamError(`服务端暂时不可用 (HTTP ${response.status})`);
          },
          onmessage(ev) {
            if (ev.id) {
              lastEventIdRef.current = ev.id;
              headers['Last-Event-ID'] = ev.id;
            }
            if (!ev.data || ev.data.trim() === '') {
              return;
            }
            try {
              const parsed = JSON.parse(ev.data) as RunEventEnvelope;
              const eventType = ev.event || parsed.type || 'message';
              dispatch({
                type: 'SSE_EVENT',
                eventType,
                envelope: parsed,
              });

              if (eventType === 'run_finished' || eventType === 'clarification_required') {
                streamClosedNormally = true;
                controller.abort();
                if (eventType === 'run_finished') {
                  const status = String(
                    asRecord(parsed.payload).status ?? 'succeeded',
                  ) as RunStatus;
                  onFinishedRef.current?.(targetRunId, status);
                }
              }
            } catch {
              // Ignore non-JSON heartbeat/comment frames
            }
          },
          onclose() {
            if (streamClosedNormally || controller.signal.aborted) {
              return;
            }
            throw new RetryableStreamError('连接意外中断，正在按 Last-Event-ID 续传');
          },
          onerror(err) {
            if (controller.signal.aborted || streamClosedNormally) {
              throw err;
            }
            if (err instanceof FatalStreamError) {
              dispatch({ type: 'STREAM_ERROR', message: err.message });
              throw err;
            }
            retryAttempts += 1;
            if (retryAttempts > maxRetries) {
              dispatch({
                type: 'STREAM_ERROR',
                message: 'SSE 连接多次中断，请点击重新连接继续获取结果',
              });
              throw err;
            }
            dispatch({ type: 'SET_CONNECTION_STATE', value: 'reconnecting' });
            return Math.min(1000 * 2 ** (retryAttempts - 1), 8000);
          },
        });
      };

      try {
        await openConnection();
      } catch {
        // Handled in onerror or aborted normally
      } finally {
        if (!controller.signal.aborted) {
          dispatch({ type: 'SET_STREAMING', value: false });
        }
      }
    },
    [],
  );

  useEffect(() => {
    if (!runId) {
      abortRef.current?.abort();
      lastEventIdRef.current = null;
      dispatch({ type: 'RESET', runId: null });
      return;
    }

    const connId = ++connectCounterRef.current;
    void startStream(runId, true);

    return () => {
      if (connectCounterRef.current === connId) {
        abortRef.current?.abort();
      }
    };
  }, [runId, startStream]);

  const reconnect = useCallback(() => {
    if (!runId) return;
    void startStream(runId, false);
  }, [runId, startStream]);

  const clearClarificationAndResumeStream = useCallback(() => {
    if (!runId) return;
    dispatch({ type: 'CLEAR_CLARIFICATION' });
    void startStream(runId, false);
  }, [runId, startStream]);

  const reset = useCallback(() => {
    abortRef.current?.abort();
    lastEventIdRef.current = null;
    dispatch({ type: 'RESET', runId: null });
  }, []);

  return {
    state,
    reconnect,
    clearClarificationAndResumeStream,
    reset,
  };
}
