import { apiClient } from '@/api/client';
import type {
  AdminUsageResponse,
  AgentRun,
  AlertEvent,
  BatchStatusResponse,
  Conversation,
  ConversationListResponse,
  DatasetPageResponse,
  FewshotExample,
  MessageListResponse,
  MetricDef,
  MonitorDraft,
  MonitorRule,
  Report,
  SimClock,
  SqlAuditLog,
  TokenResponse,
  User,
  ValueIndexItem,
} from '@/types';

function unwrapList<T>(data: unknown): T[] {
  if (Array.isArray(data)) return data as T[];
  if (data && typeof data === 'object') {
    const obj = data as Record<string, unknown>;
    if (Array.isArray(obj.items)) return obj.items as T[];
    if (Array.isArray(obj.metrics)) return obj.metrics as T[];
    if (Array.isArray(obj.values)) return obj.values as T[];
    if (Array.isArray(obj.rules)) return obj.rules as T[];
    if (Array.isArray(obj.alerts)) return obj.alerts as T[];
    if (Array.isArray(obj.reports)) return obj.reports as T[];
    if (Array.isArray(obj.fewshots)) return obj.fewshots as T[];
    if (Array.isArray(obj.logs)) return obj.logs as T[];
  }
  return [];
}

function triggerBlobDownload(blob: Blob, filename: string): void {
  const url = window.URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  window.URL.revokeObjectURL(url);
}

// ==================== Auth ====================

export async function loginApi(payload: {
  username: string;
  password: string;
}): Promise<TokenResponse> {
  const { data } = await apiClient.post<TokenResponse>('/api/auth/login', payload);
  return data;
}

export async function registerApi(payload: {
  username: string;
  password: string;
}): Promise<TokenResponse> {
  const { data } = await apiClient.post<TokenResponse>('/api/auth/register', payload);
  return data;
}

export async function logoutApi(refreshToken: string): Promise<void> {
  await apiClient.post('/api/auth/logout', { refresh_token: refreshToken });
}

export async function getMeApi(): Promise<User> {
  const { data } = await apiClient.get<User>('/api/me');
  return data;
}

// ==================== Conversations ====================

export async function listConversationsApi(params?: {
  page?: number;
  page_size?: number;
  kind?: 'chat' | 'alert';
}): Promise<ConversationListResponse> {
  const { data } = await apiClient.get<ConversationListResponse>('/api/conversations', {
    params: { page: 1, page_size: 50, ...params },
  });
  return data;
}

export async function createConversationApi(title = '新对话'): Promise<Conversation> {
  const { data } = await apiClient.post<Conversation>('/api/conversations', { title });
  return data;
}

export async function renameConversationApi(
  id: string,
  title: string,
): Promise<Conversation> {
  const { data } = await apiClient.patch<Conversation>(`/api/conversations/${id}`, {
    title,
  });
  return data;
}

export async function deleteConversationApi(id: string): Promise<void> {
  await apiClient.delete(`/api/conversations/${id}`);
}

export async function listMessagesApi(
  conversationId: string,
  limit = 200,
): Promise<MessageListResponse> {
  const { data } = await apiClient.get<MessageListResponse>(
    `/api/conversations/${conversationId}/messages`,
    { params: { limit } },
  );
  return data;
}

// ==================== Runs & Feedback ====================

export async function createRunApi(
  conversationId: string,
  query: string,
): Promise<{ run_id: string; status?: string }> {
  const { data } = await apiClient.post<Record<string, unknown>>(
    `/api/conversations/${conversationId}/runs`,
    { query },
  );
  const runId = String(data.run_id ?? data.id ?? '');
  return { run_id: runId, status: data.status ? String(data.status) : 'queued' };
}

export async function getRunApi(runId: string): Promise<AgentRun> {
  const { data } = await apiClient.get<AgentRun>(`/api/runs/${runId}`);
  return {
    ...data,
    id: data.id ?? data.run_id ?? runId,
  };
}

export async function resumeRunApi(runId: string, answer: string): Promise<unknown> {
  const { data } = await apiClient.post(`/api/runs/${runId}/resume`, { answer });
  return data;
}

export async function cancelRunApi(runId: string): Promise<unknown> {
  const { data } = await apiClient.post(`/api/runs/${runId}/cancel`);
  return data;
}

export async function submitFeedbackApi(
  messageId: number,
  rating: 1 | -1,
  comment?: string,
): Promise<unknown> {
  const { data } = await apiClient.post(`/api/messages/${messageId}/feedback`, {
    rating,
    comment,
  });
  return data;
}

// ==================== Datasets ====================

export async function getDatasetPageApi(
  datasetId: string,
  page = 1,
  pageSize = 20,
): Promise<DatasetPageResponse> {
  const { data } = await apiClient.get<Record<string, unknown>>(
    `/api/datasets/${datasetId}`,
    {
      params: { page, page_size: pageSize },
    },
  );
  const rows = (Array.isArray(data.rows)
    ? data.rows
    : Array.isArray(data.items)
      ? data.items
      : []) as Record<string, unknown>[];
  const columns = (Array.isArray(data.columns)
    ? data.columns
    : rows.length > 0
      ? Object.keys(rows[0])
      : []) as string[];
  return {
    dataset_id: String(data.dataset_id ?? data.id ?? datasetId),
    columns,
    rows,
    total: Number(data.total ?? data.row_count ?? rows.length),
    page: Number(data.page ?? page),
    page_size: Number(data.page_size ?? pageSize),
    truncated: Boolean(data.truncated),
    sql: typeof data.sql === 'string' ? data.sql : undefined,
  };
}

export async function downloadDatasetCsvApi(datasetId: string): Promise<void> {
  const response = await apiClient.get<Blob>(`/api/datasets/${datasetId}/export.csv`, {
    responseType: 'blob',
  });
  triggerBlobDownload(response.data, `dataset-${datasetId}.csv`);
}

// ==================== Reports ====================

export async function listReportsApi(): Promise<Report[]> {
  const { data } = await apiClient.get<unknown>('/api/reports');
  return unwrapList<Report>(data);
}

export async function createReportApi(payload: {
  topic: string;
  period: string;
}): Promise<Report> {
  const { data } = await apiClient.post<Report>('/api/reports', payload);
  return data;
}

export async function getReportApi(reportId: string): Promise<Report> {
  const { data } = await apiClient.get<Report>(`/api/reports/${reportId}`);
  return data;
}

export async function downloadReportMarkdownApi(
  reportId: string,
  topic?: string,
): Promise<void> {
  const response = await apiClient.get<Blob>(`/api/reports/${reportId}/export`, {
    params: { format: 'md' },
    responseType: 'blob',
  });
  const safeName = (topic ?? reportId)
    .replace(/[\\/:*?"<>|]/g, '_')
    .slice(0, 48);
  triggerBlobDownload(response.data, `${safeName}.md`);
}

// ==================== Monitors ====================

export async function listMonitorsApi(): Promise<MonitorRule[]> {
  const { data } = await apiClient.get<unknown>('/api/monitors');
  return unwrapList<MonitorRule>(data);
}

export async function draftMonitorApi(nlText: string): Promise<MonitorDraft> {
  const { data } = await apiClient.post<MonitorDraft>('/api/monitors/draft', {
    nl_text: nlText,
  });
  return data;
}

export async function createMonitorApi(payload: {
  name: string;
  nl_text: string;
  dsl_json?: Record<string, unknown> | null;
  sql: string;
  operator: '>' | '>=' | '<' | '<=' | '==';
  threshold: number;
  cron: string;
  time_source: 'sim' | 'real';
  cooldown_minutes: number;
  auto_diagnose: boolean;
  webhook_url?: string | null;
}): Promise<MonitorRule> {
  const { data } = await apiClient.post<MonitorRule>('/api/monitors', payload);
  return data;
}

export async function updateMonitorApi(
  id: number,
  payload: Partial<{
    name: string;
    threshold: number;
    operator: '>' | '>=' | '<' | '<=' | '==';
    cron: string;
    time_source: 'sim' | 'real';
    cooldown_minutes: number;
    auto_diagnose: boolean;
    webhook_url: string | null;
    is_active: boolean;
  }>,
): Promise<MonitorRule> {
  const { data } = await apiClient.patch<MonitorRule>(`/api/monitors/${id}`, payload);
  return data;
}

export async function deleteMonitorApi(id: number): Promise<void> {
  await apiClient.delete(`/api/monitors/${id}`);
}

export async function triggerMonitorApi(id: number): Promise<Record<string, unknown>> {
  const { data } = await apiClient.post<Record<string, unknown>>(
    `/api/monitors/${id}/trigger`,
  );
  return data;
}

export async function listMonitorAlertsApi(ruleId: number): Promise<AlertEvent[]> {
  const { data } = await apiClient.get<unknown>(`/api/monitors/${ruleId}/alerts`);
  return unwrapList<AlertEvent>(data);
}

// ==================== Semantic (Admin) ====================

export async function listMetricsApi(): Promise<MetricDef[]> {
  const { data } = await apiClient.get<unknown>('/api/semantic/metrics');
  return unwrapList<MetricDef>(data);
}

export async function createMetricApi(payload: MetricDef): Promise<MetricDef> {
  const { data } = await apiClient.post<MetricDef>('/api/semantic/metrics', payload);
  return data;
}

export async function updateMetricApi(payload: MetricDef): Promise<MetricDef> {
  const { data } = await apiClient.put<MetricDef>('/api/semantic/metrics', payload);
  return data;
}

export async function searchValuesApi(q: string): Promise<ValueIndexItem[]> {
  const { data } = await apiClient.get<unknown>('/api/semantic/values', {
    params: { q },
  });
  return unwrapList<ValueIndexItem>(data);
}

export async function listFewshotsApi(status?: string): Promise<FewshotExample[]> {
  const { data } = await apiClient.get<unknown>('/api/fewshots', {
    params: status && status !== 'all' ? { status } : undefined,
  });
  return unwrapList<FewshotExample>(data);
}

export async function approveFewshotApi(id: number): Promise<FewshotExample> {
  const { data } = await apiClient.post<FewshotExample>(`/api/fewshots/${id}/approve`);
  return data;
}

export async function rejectFewshotApi(id: number): Promise<FewshotExample> {
  const { data } = await apiClient.post<FewshotExample>(`/api/fewshots/${id}/reject`);
  return data;
}

// ==================== Admin ====================

export async function getAdminUsageApi(days = 14): Promise<AdminUsageResponse> {
  const { data } = await apiClient.get<AdminUsageResponse>('/api/admin/usage', {
    params: { days },
  });
  return data;
}

export async function listAuditLogsApi(params?: {
  limit?: number;
  status?: string;
}): Promise<SqlAuditLog[]> {
  const { data } = await apiClient.get<unknown>('/api/admin/audit-logs', {
    params: {
      limit: params?.limit ?? 100,
      ...(params?.status && params.status !== 'all' ? { status: params.status } : {}),
    },
  });
  return unwrapList<SqlAuditLog>(data);
}

export async function getBatchStatusApi(): Promise<BatchStatusResponse> {
  const { data } = await apiClient.get<BatchStatusResponse>('/api/admin/batch-status');
  return data;
}

export async function triggerBatchTagApi(payload?: {
  batch_size?: number;
  max_batches?: number;
}): Promise<Record<string, unknown>> {
  const { data } = await apiClient.post<Record<string, unknown>>(
    '/api/admin/batch-tag',
    payload ?? { batch_size: 20, max_batches: 2 },
  );
  return data;
}

export async function getSimClockApi(): Promise<SimClock> {
  const { data } = await apiClient.get<SimClock>('/api/admin/sim-clock');
  return data;
}

export async function updateSimClockApi(payload: {
  sim_now?: string;
  running?: boolean;
  speed_seconds_per_day?: number;
}): Promise<SimClock> {
  const { data } = await apiClient.put<SimClock>('/api/admin/sim-clock', payload);
  return data;
}
