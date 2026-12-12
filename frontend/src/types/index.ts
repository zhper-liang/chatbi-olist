export type UserRole = 'admin' | 'analyst' | 'seller';

export interface User {
  id: number;
  username: string;
  role: UserRole;
  seller_id: string | null;
  daily_token_quota?: number;
  created_at?: string;
}

export interface TokenResponse {
  access_token: string;
  refresh_token: string;
  token_type?: string;
  expires_in?: number;
  user: User;
}

export interface Conversation {
  id: string;
  user_id: number;
  title: string;
  kind: 'chat' | 'alert';
  created_at: string;
  updated_at: string;
}

export interface ConversationListResponse {
  items: Conversation[];
  total: number;
  page: number;
  page_size: number;
}

export interface DatasetHandle {
  dataset_id: string;
  row_count: number;
  columns: string[];
  dtypes?: Record<string, string>;
  preview_rows?: Record<string, unknown>[];
  truncated?: boolean;
  sql?: string;
}

export interface DatasetPageResponse {
  dataset_id: string;
  columns: string[];
  rows: Record<string, unknown>[];
  total: number;
  page: number;
  page_size: number;
  truncated?: boolean;
  sql?: string;
}

export interface ChartItem {
  chart_id: string;
  title?: string;
  chart_type?: string;
  option: Record<string, unknown>;
}

export interface EvidenceItem {
  id?: string;
  kind?: 'review' | 'sql' | 'attribution' | 'forecast' | string;
  title?: string;
  review_id?: string;
  order_id?: string;
  score?: number;
  category_cn?: string;
  customer_state?: string;
  comment_pt?: string;
  comment_zh?: string;
  comment_title?: string;
  topics?: string[];
  sentiment?: string;
  sql?: string;
  description?: string;
  content?: Record<string, unknown>;
}

export interface SqlToolCallItem {
  seq: number;
  tool: string;
  args: Record<string, unknown>;
  sql?: string;
  dsl?: Record<string, unknown>;
  channel?: 'dsl' | 'sql' | string;
  retries?: SqlRetryItem[];
}

export interface SqlRetryItem {
  seq: number;
  attempt: number;
  error: string;
}

export interface ClarificationPayload {
  question: string;
  options: string[];
}

export interface MessagePayload {
  route?: string;
  datasets?: DatasetHandle[] | Record<string, DatasetHandle>;
  charts?: ChartItem[];
  evidences?: EvidenceItem[];
  evidence?: EvidenceItem[];
  sqls?: string[];
  tool_calls?: SqlToolCallItem[];
  clarification?: ClarificationPayload | null;
  report_card?: { report_id?: string; topic?: string; period?: string };
  card?: {
    kind?: string;
    report_id?: string;
    topic?: string;
    period?: string;
    [key: string]: unknown;
  };
  monitor_draft?: MonitorDraft;
  [key: string]: unknown;
}

export interface Message {
  id: number;
  conversation_id: string;
  role: 'user' | 'assistant' | 'system';
  content: string;
  run_id: string | null;
  payload_json: MessagePayload | null;
  created_at: string;
}

export interface MessageListResponse {
  items: Message[];
  total: number;
}

export type RunStatus =
  | 'queued'
  | 'running'
  | 'waiting_input'
  | 'succeeded'
  | 'failed'
  | 'canceled';

export interface AgentRun {
  id: string;
  run_id?: string;
  conversation_id: string;
  user_id?: number;
  status: RunStatus;
  route?: string | null;
  query: string;
  tokens_in?: number;
  tokens_out?: number;
  cost?: number | string;
  latency_ms?: number | null;
  first_token_ms?: number | null;
  error?: string | null;
  created_at?: string;
  updated_at?: string;
}

export interface RunEventEnvelope {
  run_id?: string;
  seq: number;
  ts?: string;
  node?: string;
  type?: string;
  payload?: Record<string, unknown>;
}

export interface ThoughtStepItem {
  key: string;
  node: string;
  title: string;
  status: 'running' | 'done' | 'error';
  description?: string;
  durationMs?: number;
  seq: number;
}

export interface ReportSection {
  id: number;
  report_id?: string;
  idx: number;
  title: string;
  sub_query: string;
  status: 'pending' | 'running' | 'done' | 'failed';
  result_json?: {
    answer?: string;
    content?: string;
    summary?: string;
    charts?: ChartItem[];
    datasets?: DatasetHandle[] | Record<string, DatasetHandle>;
    evidences?: EvidenceItem[];
    sqls?: string[];
    [key: string]: unknown;
  } | null;
  error?: string | null;
  updated_at?: string;
}

export interface Report {
  id: string;
  user_id?: number;
  topic: string;
  period: string;
  status: 'queued' | 'planning' | 'running' | 'finalizing' | 'done' | 'failed';
  plan_json?: Record<string, unknown> | null;
  content_json?: {
    executive_summary?: string;
    consistency_notes?: string;
    markdown?: string;
    sections?: Array<{
      idx?: number;
      title: string;
      status?: string;
      content?: string;
      answer?: string;
      charts?: ChartItem[];
      error?: string | null;
    }>;
    [key: string]: unknown;
  } | null;
  markdown?: string | null;
  markdown_rel_path?: string | null;
  sections?: ReportSection[];
  created_at: string;
  updated_at?: string;
}

export interface MonitorTrendPoint {
  date: string;
  value: number | null;
}

export interface MonitorDraft {
  name: string;
  nl_text?: string;
  metric?: string;
  operator: '>' | '>=' | '<' | '<=' | '==';
  threshold: number;
  cron: string;
  sql: string;
  dsl_json?: Record<string, unknown> | null;
  window_days?: number;
  baseline_value?: number | null;
  current_value?: number | null;
  would_trigger_now?: boolean;
  trend?: MonitorTrendPoint[];
  trend_14d?: MonitorTrendPoint[];
  preview_series?: MonitorTrendPoint[];
}

export interface MonitorRule {
  id: number;
  user_id?: number;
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
  is_active: boolean;
  next_run_at?: string | null;
  last_value?: number | null;
  last_alert_at?: string | null;
  created_at?: string;
  updated_at?: string;
}

export interface AlertEvent {
  id: number;
  rule_id: number;
  window_start: string;
  value: number;
  threshold: number;
  diagnosis_run_id?: string | null;
  diagnosis_summary?: string | null;
  conversation_id?: string | null;
  notify_status: 'pending' | 'sent' | 'failed' | 'skipped' | string;
  created_at?: string;
}

export interface MetricDef {
  name: string;
  label: string;
  aliases?: string[];
  base: string;
  type?: 'standard' | 'ratio' | 'custom_sql' | string;
  expr?: string | null;
  numerator?: string | null;
  denominator?: string | null;
  template?: string | null;
  default_filters?: string[];
  time_field?: string;
  dimensions?: string[];
}

export interface ValueIndexItem {
  id?: number;
  table_name: string;
  column_name: string;
  value: string;
  aliases: string[];
  lang?: string;
  score?: number | null;
  trgm_score?: number | null;
  vec_score?: number | null;
}

export interface FewshotExample {
  id: number;
  question: string;
  dsl_json?: Record<string, unknown> | null;
  sql?: string | null;
  status: 'pending' | 'approved' | 'rejected';
  has_embedding?: boolean;
  created_at?: string;
  updated_at?: string;
}

export interface AdminUsageDay {
  date: string;
  runs: number;
  tokens_in: number;
  tokens_out: number;
  total_tokens?: number;
  cost: number;
  p95_latency_ms?: number | null;
}

export interface AdminUsageModel {
  model: string;
  calls: number;
  tokens_in: number;
  tokens_out: number;
  cost: number;
  avg_latency_ms?: number;
  error_rate?: number;
}

export interface AdminUsageResponse {
  total_runs?: number;
  succeeded_runs?: number;
  failed_runs?: number;
  total_tokens?: number;
  total_tokens_in?: number;
  total_tokens_out?: number;
  total_cost?: number;
  p50_latency_ms?: number | null;
  p95_latency_ms?: number | null;
  avg_first_token_ms?: number | null;
  cache_hit_rate?: number | null;
  sql_total?: number;
  sql_failed?: number;
  sql_rejected?: number;
  sql_fail_rate?: number | null;
  sql_failure_rate?: number | null;
  daily?: AdminUsageDay[];
  by_day?: AdminUsageDay[];
  by_model?: AdminUsageModel[];
  models?: AdminUsageModel[];
}

export interface SqlAuditLog {
  id: number;
  user_id?: number | null;
  run_id?: string | null;
  channel: 'dsl' | 'sql' | string;
  raw_sql: string;
  safe_sql?: string | null;
  status: 'ok' | 'rejected' | 'error' | string;
  reject_reason?: string | null;
  rows?: number | null;
  duration_ms?: number | null;
  created_at: string;
}

export interface BatchStatusResponse {
  total_nonempty_reviews: number;
  tagged_reviews: number;
  untagged_reviews: number;
  progress_pct: number;
}

export interface SimClock {
  id?: number;
  sim_now: string;
  running: boolean;
  speed_seconds_per_day: number;
  updated_at?: string;
}
