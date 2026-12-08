import type {
  BalanceHistoryRow,
  DispatchJob,
  SystemConfigs,
  SystemState,
} from "../types/checkin";

export const SESSION_KEY = "daily-checkin-password";

export class ApiError extends Error {
  status: number;
  code?: string;

  constructor(status: number, message: string, code?: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
  }
}

export function resolveApiBase(
  loc: Pick<Location, "hostname" | "protocol" | "port"> | undefined =
    typeof window !== "undefined" ? window.location : undefined,
  override?: string,
): string {
  const custom =
    override ??
    (typeof window !== "undefined"
      ? (window as Window & { API_BASE?: string }).API_BASE
      : undefined);
  if (custom) return custom;

  if (!loc) return "http://127.0.0.1:8765";

  const { hostname, protocol, port } = loc;
  if (
    hostname === "check.example.com" ||
    hostname === "check-api.example.com"
  ) {
    return port
      ? `${protocol}//${hostname}:8765`
      : "https://check-api.example.com";
  }
  if (
    hostname === "check.mangoqwq.com" ||
    hostname === "check-api.mangoqwq.com"
  ) {
    return port
      ? `${protocol}//${hostname}:8765`
      : "https://check-api.mangoqwq.com";
  }
  return "http://127.0.0.1:8765";
}

export function apiUrl(path: string): string {
  const base = resolveApiBase().replace(/\/+$/, "");
  return `${base}${path.startsWith("/") ? path : `/${path}`}`;
}

export function getStoredPassword(): string {
  try {
    return localStorage.getItem(SESSION_KEY) || "";
  } catch {
    return "";
  }
}

export function setStoredPassword(password: string): void {
  authEpoch += 1;
  try {
    if (password) {
      localStorage.setItem(SESSION_KEY, password);
    } else {
      localStorage.removeItem(SESSION_KEY);
    }
  } catch {
    // Ignore storage restriction errors in sandboxed frames
  }
}

let currentCsrf = "";
let authEpoch = 0;
let onAuthLockedHandler: (() => void) | null = null;
let onRefreshCsrfHandler: (() => Promise<string>) | null = null;

export function bumpAuthEpoch(): number {
  authEpoch += 1;
  return authEpoch;
}

export function setClientCsrf(token: string | undefined): void {
  if (typeof token === "string") currentCsrf = token;
}

export function registerAuthHandlers(handlers: {
  onAuthLocked?: () => void;
  onRefreshCsrf?: () => Promise<string>;
}): void {
  onAuthLockedHandler = handlers.onAuthLocked || null;
  onRefreshCsrfHandler = handlers.onRefreshCsrf || null;
}

export interface RequestOptions {
  method?: "GET" | "POST";
  body?: unknown;
  timeoutMs?: number;
  passwordOverride?: string;
  isRetry?: boolean;
}

export async function apiRequest<T = unknown>(
  path: string,
  options: RequestOptions = {},
): Promise<T> {
  const {
    method = "POST",
    body,
    timeoutMs = 15000,
    passwordOverride,
    isRetry = false,
  } = options;

  const headers: Record<string, string> = {};
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
  }
  const pwd = passwordOverride ?? getStoredPassword();
  if (pwd) {
    headers["X-DailyCheckin-Password"] = pwd;
  }
  if (method !== "GET" && currentCsrf) {
    headers["X-CSRF-Token"] = currentCsrf;
  }

  const reqAuthEpoch = authEpoch;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  let resp: Response;
  try {
    resp = await fetch(apiUrl(path), {
      method,
      headers,
      body: body !== undefined ? JSON.stringify(body) : undefined,
      cache: "no-store",
      signal: controller.signal,
    });
  } catch (err) {
    if (err instanceof Error && err.name === "AbortError") {
      throw new ApiError(0, "请求超时，请检查后端连接");
    }
    throw new ApiError(
      0,
      err instanceof Error ? err.message : "网络请求失败，请检查后端服务",
    );
  } finally {
    clearTimeout(timer);
  }

  if (resp.status === 401) {
    if (reqAuthEpoch === authEpoch && !passwordOverride) {
      onAuthLockedHandler?.();
    }
    throw new ApiError(401, "请提供有效的控制台访问密码");
  }

  if (resp.status === 429) {
    throw new ApiError(429, "尝试次数过多，请稍后再试");
  }

  if (resp.status === 403 && !isRetry && method !== "GET") {
    let shouldRetryCsrf = false;
    try {
      const errJson = (await resp.clone().json()) as { error?: string };
      if (errJson?.error === "csrf" && onRefreshCsrfHandler) {
        const freshCsrf = await onRefreshCsrfHandler();
        if (freshCsrf) {
          currentCsrf = freshCsrf;
          shouldRetryCsrf = true;
        }
      }
    } catch {
      // Fall through to standard error handling
    }
    if (shouldRetryCsrf) {
      return await apiRequest<T>(path, { ...options, isRetry: true });
    }
  }

  if (!resp.ok) {
    let errMessage = `HTTP ${resp.status}`;
    let errCode: string | undefined;
    try {
      const errJson = (await resp.json()) as { error?: string };
      if (errJson?.error) {
        errMessage = errJson.error;
        errCode = errJson.error;
      }
    } catch {
      // Non-JSON error body
    }
    throw new ApiError(resp.status, errMessage, errCode);
  }

  return (await resp.json()) as T;
}

export async function unlockWithPassword(password: string): Promise<SystemState> {
  const data = await apiRequest<SystemState>("/api/state", {
    method: "GET",
    passwordOverride: password,
  });
  setStoredPassword(password);
  if (data.csrf) setClientCsrf(data.csrf);
  return data;
}

export async function fetchState(): Promise<SystemState> {
  const data = await apiRequest<SystemState>("/api/state", { method: "GET" });
  if (data.csrf) setClientCsrf(data.csrf);
  return data;
}

export interface TriggerRunResponse {
  ok?: boolean;
  mode?: "local" | "remote" | string;
  job_id?: number;
  node?: string;
  jobs?: Array<{ job_id: number; node: string; sites?: string[] }>;
}

export function triggerRun(sites: string[]): Promise<TriggerRunResponse> {
  return apiRequest<TriggerRunResponse>("/api/run", {
    method: "POST",
    body: { sites },
  });
}

export interface MutationDispatchResponse {
  ok?: boolean;
  queued?: boolean;
  mode?: "local" | "remote" | string;
  job_id?: number;
  node?: string;
  propagated?: boolean;
  site?: string;
  day?: string;
  status?: string;
  action?: string;
  deleted_tasks?: number;
  balance?: {
    amount?: number;
    currency?: string;
    raw_text?: string;
  };
}

export function createTask(payload: {
  name: string;
  url: string;
  provider?: string;
  checkin_mode: "auto" | "manual";
  tags?: string;
}): Promise<MutationDispatchResponse> {
  return apiRequest<MutationDispatchResponse>("/api/tasks", {
    method: "POST",
    body: payload,
  });
}

export function toggleTaskComplete(
  name: string,
  day: string,
): Promise<MutationDispatchResponse> {
  return apiRequest<MutationDispatchResponse>("/api/tasks/complete", {
    method: "POST",
    body: { name, day },
  });
}

export function updateSite(payload: {
  name: string;
  url?: string;
  provider?: string;
  checkin_mode?: "auto" | "manual";
  tags?: string;
  enabled?: boolean;
}): Promise<MutationDispatchResponse> {
  return apiRequest<MutationDispatchResponse>("/api/sites/update", {
    method: "POST",
    body: payload,
  });
}

export function deleteSite(name: string): Promise<MutationDispatchResponse> {
  return apiRequest<MutationDispatchResponse>("/api/sites/delete", {
    method: "POST",
    body: { name },
  });
}

export function saveSiteBalance(payload: {
  name: string;
  amount: string | number;
  currency: string;
  raw_text?: string;
  day?: string;
}): Promise<MutationDispatchResponse> {
  return apiRequest<MutationDispatchResponse>("/api/sites/balance", {
    method: "POST",
    body: payload,
  });
}

export function fetchBalanceHistory(
  site: string,
): Promise<{ history: BalanceHistoryRow[] }> {
  return apiRequest<{ history: BalanceHistoryRow[] }>(
    `/api/sites/balance/history?site=${encodeURIComponent(site)}`,
    { method: "GET" },
  );
}

export function bindCredential(payload: {
  site: string;
  kind: string;
  secret: string;
  label?: string;
}): Promise<MutationDispatchResponse> {
  return apiRequest<MutationDispatchResponse>("/api/credentials", {
    method: "POST",
    body: payload,
  });
}

export function deleteCredential(ref: string): Promise<MutationDispatchResponse> {
  return apiRequest<MutationDispatchResponse>("/api/credentials/delete", {
    method: "POST",
    body: { ref },
  });
}

export function fetchConfig(): Promise<{ ok?: boolean; configs: SystemConfigs }> {
  return apiRequest<{ ok?: boolean; configs: SystemConfigs }>("/api/config", {
    method: "GET",
  });
}

export function updateConfig(
  configs: Partial<SystemConfigs>,
): Promise<MutationDispatchResponse> {
  return apiRequest<MutationDispatchResponse>("/api/config/update", {
    method: "POST",
    body: { configs },
  });
}

export function testAiChannel(
  payload:
    | {
        ai_inspector_base_url: string;
        ai_inspector_api_key: string;
        ai_inspector_model: string;
      }
    | {
        channel_name: string;
        base_url: string;
        api_key: string;
        model: string;
      },
): Promise<{ ok: boolean; latency_ms?: number; sample_reply?: string }> {
  return apiRequest<{ ok: boolean; latency_ms?: number; sample_reply?: string }>(
    "/api/ai/test",
    { method: "POST", body: payload, timeoutMs: 30000 },
  );
}

export function testNotifyChannel(payload: {
  tg_bot_token: string;
  tg_chat_id: string;
}): Promise<{ ok: boolean }> {
  return apiRequest<{ ok: boolean }>("/api/notify/test", {
    method: "POST",
    body: payload,
    timeoutMs: 25000,
  });
}

export async function trackDispatchJob(
  jobId: number | undefined,
  refresh: () => Promise<SystemState | null>,
  timeoutMs = 20000,
  options?: { shouldStop?: () => boolean },
): Promise<DispatchJob | null> {
  if (typeof jobId !== "number") return null;
  const deadline = Date.now() + timeoutMs;
  let delayMs = 400;
  while (Date.now() < deadline) {
    if (options?.shouldStop?.()) return null;
    await new Promise((r) => setTimeout(r, delayMs));
    if (options?.shouldStop?.()) return null;
    delayMs = Math.min(delayMs * 2, 2000);
    try {
      const fresh = await refresh();
      if (options?.shouldStop?.()) return null;
      const job = fresh?.jobs?.find((j) => j.id === jobId);
      if (
        job &&
        (job.status === "done" ||
          job.status === "failed" ||
          job.status === "delivery_failed")
      ) {
        return job;
      }
    } catch {
      // Transient polling error; continue until deadline
    }
  }
  return null;
}
