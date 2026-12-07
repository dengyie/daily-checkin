export type ViewId =
  | "overview"
  | "tasks"
  | "manual"
  | "history"
  | "queue"
  | "health"
  | "site-manage"
  | "credentials"
  | "batch-config";

export interface TaskRow {
  site_id?: number;
  name: string;
  url?: string;
  provider?: string;
  checkin_mode?: "auto" | "manual" | string;
  tags?: string;
  status: string;
  last_reason?: string;
  credential_ref?: string;
  source?: string;
  obsidian_path?: string;
  site_created_at?: string;
  site_health_status?: string;
  site_health_reason?: string;
  site_health_failures?: number;
  last_balance?: number | null;
  last_balance_text?: string;
  last_balance_currency?: string;
  balance_updated_at?: string;
  task_reward_text?: string;
  last_reward_text?: string;
  task_reward_amount?: number | null;
  last_reward_amount?: number | null;
  node?: string;
  cross_node_conflict?: boolean;
  competing_nodes?: string[];
  enabled?: boolean | number;
}

export interface CredentialRow {
  ref: string;
  site?: string;
  kind: "token" | "cookie" | "password" | string;
  label?: string;
  updated_at?: string;
}

export interface EvidenceTraceStep {
  name?: string;
  action?: string;
  detail?: string;
  status?: string;
  error?: string;
  duration_ms?: number;
}

export interface ParsedEvidence {
  trace?: EvidenceTraceStep[];
  identity?: unknown;
  pre_state?: unknown;
  action?: unknown;
  transition?: unknown;
  post_state?: unknown;
  confirmation?: unknown;
  post?: unknown;
  attribution?: string | Record<string, unknown>;
  projection_status?: unknown;
  projection_reason?: unknown;
  balance?: unknown;
  [key: string]: unknown;
}

export interface RunItem {
  site_name?: string;
  site?: string;
  status: string;
  provider?: string;
  latency_ms?: number;
  duration_ms?: number;
  reason?: string;
  stage?: string;
  created_at?: string;
  evidence_json?: string | Record<string, unknown> | null;
}

export interface RunRecord {
  id: number;
  day?: string;
  source?: string;
  started_at?: string;
  finished_at?: string;
  exit_code?: number | null;
  items?: RunItem[];
}

export interface DispatchNode {
  name: string;
  base_url?: string;
  last_seen_at?: string;
  online: boolean;
}

export interface DispatchJob {
  id: number;
  kind: string;
  node?: string;
  status: string;
  created_at?: string;
  started_at?: string;
  finished_at?: string;
  exit_code?: number | null;
  message?: string;
}

export interface DispatchInfo {
  mode: "local" | "remote" | string;
  authority?: "single_db" | "replica" | string;
  default_node?: string;
  nodes?: DispatchNode[];
}

export interface HistoryDay {
  day: string;
  total: number;
  done_count: number;
  fail_count: number;
  pending_count: number;
}

export interface AiInspectionSiteFinding {
  site?: string;
  site_name?: string;
  category?: string;
  confidence?: number;
  root_cause?: string;
  suggested_action?: string;
  recommended_action?: string;
  can_auto_retry?: boolean;
  evidence_snippet?: string;
}

export interface AiInspectionRemediation {
  site_name: string;
  action: string;
  status: string;
}

export interface AiInspectionStructured {
  channel_name?: string;
  fallback_chain?: string[];
  inspections?: AiInspectionSiteFinding[];
  sites?: AiInspectionSiteFinding[];
}

export interface AiInspection {
  id?: number;
  day?: string;
  model?: string;
  status?: string;
  latency_ms?: number;
  prompt_tokens?: number;
  completion_tokens?: number;
  summary?: string;
  created_at?: string;
  structured_json?: string | AiInspectionStructured;
  remediation_log?: string | AiInspectionRemediation[];
}

export interface BalanceHistoryRow {
  day: string;
  amount: number | null;
  raw_text?: string;
  currency?: string;
  source?: string;
  reward_amount?: number | null;
  reward_text?: string;
  created_at?: string;
}

export interface SystemConfigs {
  schedule_cron_time: string;
  batch_timeout_s: string;
  site_timeout_s: string;
  sso_timeout_s: string;
  cf_wait_s: string;
  captcha_wait_s: string;
  connect_retries: string;
  tg_notify_enabled: string;
  tg_bot_token: string;
  tg_chat_id: string;
  tg_notify_policy: string;
  ai_inspector_enabled: string;
  ai_inspector_policy: string;
  ai_inspector_base_url: string;
  ai_inspector_api_key: string;
  ai_inspector_model: string;
  ai_inspector_fallback_enabled: string;
  ai_inspector_fallback_base_url: string;
  ai_inspector_fallback_api_key: string;
  ai_inspector_fallback_model: string;
  ai_inspector_channels?: string;
  ai_auto_retry_enabled: string;
  ai_auto_retry_max: string;
  [key: string]: string | undefined;
}

export interface SystemState {
  schema_version?: number;
  day: string;
  tasks: TaskRow[];
  credentials: CredentialRow[];
  runs: RunRecord[];
  jobs: DispatchJob[];
  history: HistoryDay[];
  total_runs_count?: number;
  ai_inspection?: AiInspection | null;
  dispatch?: DispatchInfo;
  csrf?: string;
}

export type TaskStatusFilter =
  | "all"
  | "pending"
  | "done"
  | "failed"
  | "suppressed"
  | "balance";

export type TaskSortMode =
  | "import_desc"
  | "import_asc"
  | "alpha_asc"
  | "alpha_desc"
  | "status"
  | "health"
  | "balance_desc"
  | "balance_asc";

export interface AppToast {
  id: string;
  message: string;
  type: "success" | "error" | "warning" | "info";
  createdAt: number;
}
