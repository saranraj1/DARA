// DARA Admin UI — Authenticated API & SSE Client
const BASE = ""; // proxied via vite.config.ts to FastAPI backend
const EXPLICIT_ADMIN_TOKEN = (import.meta.env.VITE_ADMIN_TOKEN as string | undefined) || "";

const KEY_ACCESS = "dara.access_token";
const KEY_REFRESH = "dara.refresh_token";
const KEY_USER = "dara.auth_user";

export interface AuthUser {
  username: string;
  org_id: string;
  role: string;
}

export interface StatsResponse {
  total_errors: number;
  fixed: number;
  pending: number;
  escalated: number;
  avg_confidence: number;
  active_patterns?: number;
}

export interface GuardFindingItem {
  code?: string;
  message?: string;
  reason?: string;
  severity?: string;
  line?: number;
  [k: string]: unknown;
}

export interface VerificationTelemetry {
  sandbox_used_docker?: boolean;
  repro_verified?: boolean;
  sandbox_iterations?: number;
  guard_findings?: Array<GuardFindingItem | string>;
  stage_durations?: Record<string, number>;
  pr_url?: string | null;
}

export interface AdminErrorItem extends VerificationTelemetry {
  id: string;
  error_class: string;
  message: string;
  service: string | null;
  severity: string;
  status: string;
  created_at: string;
  signature?: string;
  file_path?: string | null;
  line_number?: number | null;
  stack_trace?: string | null;
  environment?: string | null;
  source?: string | null;
  commit_sha?: string | null;
  branch?: string | null;
  fixes?: AdminFixItem[];
}

export interface AdminFixItem extends VerificationTelemetry {
  id: string;
  error_id: string;
  error_class?: string;
  service?: string;
  strategy: string | null;
  confidence: number | null;
  outcome: string | null;
  pr_url: string | null;
  files_changed: string[] | null;
  created_at: string;
  lines_changed?: number | null;
  validation_pass?: boolean | null;
  reviewer_notes?: string;
  llm_provider?: string;
  coverage_delta?: number | null;
  patch_preview?: string;
  patch_content?: string;
  fix_explanation?: string;
  test_results?: Record<string, unknown>;
  semgrep_results?: Record<string, unknown>;
}

export interface AdminPatternItem {
  id: string;
  error_class: string;
  language: string | null;
  success_rate: number | null;
  times_used: number | null;
  last_used_at: string | null;
}

export interface AdminStrategyItem {
  id: string;
  error_class: string;
  variant_name: string;
  status: string;
  acceptance_rate: number;
  total_uses: number;
  success_rate: number;
  generated_by: string;
  created_at: string;
}

export interface AdminAuditItem {
  id: string;
  action: string;
  fix_id: string;
  error_class: string;
  reviewer: string;
  comment: string;
  resource_type: string;
  created_at: string;
  confidence: number | null;
  strategy: string;
}

export interface TopologyEdgeItem {
  source_service: string;
  target_service: string;
  call_count: number;
  error_count: number;
  avg_latency_ms: number | null;
}

export interface TraceItem {
  trace_id: string;
  span_count: number;
  started_at: string | null;
  services: string[];
  error_span_count: number;
}

export interface RepoPolicyItem {
  id?: string;
  service_name: string;
  repo_full_name: string;
  default_branch: string;
  language: string;
  repair_mode: "draft_only" | "auto_merge";
  test_command?: string | null;
  auto_merge_min_confidence: number;
  require_repro_test: boolean;
  is_active: boolean;
}

export interface DaraSseEvent {
  type?: string;
  event?: string;
  error_id?: string;
  fix_id?: string;
  status?: string;
  stage?: string;
  _ts?: string;
  [k: string]: unknown;
}

export function isDemoMode(): boolean {
  if (typeof window === "undefined") return false;
  return new URLSearchParams(window.location.search).get("demo") === "true";
}

export function getAuthSession(): { accessToken: string | null; refreshToken: string | null; user: AuthUser | null } {
  if (typeof window === "undefined") return { accessToken: null, refreshToken: null, user: null };
  try {
    const accessToken = localStorage.getItem(KEY_ACCESS);
    const refreshToken = localStorage.getItem(KEY_REFRESH);
    const rawUser = localStorage.getItem(KEY_USER);
    const user = rawUser ? (JSON.parse(rawUser) as AuthUser) : null;
    return { accessToken, refreshToken, user };
  } catch {
    return { accessToken: null, refreshToken: null, user: null };
  }
}

function _isJwtExpired(token: string | null): boolean {
  if (!token) return true;
  const parts = token.split(".");
  if (parts.length !== 3) return false;
  try {
    const b64 = parts[1].replace(/-/g, "+").replace(/_/g, "/");
    const padded = b64.padEnd(b64.length + ((4 - (b64.length % 4)) % 4), "=");
    const payload = JSON.parse(atob(padded)) as { exp?: unknown };
    if (typeof payload.exp === "number") {
      return payload.exp * 1000 <= Date.now();
    }
    return false;
  } catch {
    return false;
  }
}

export function isAuthenticated(): boolean {
  if (EXPLICIT_ADMIN_TOKEN) return true;
  const { accessToken, refreshToken } = getAuthSession();
  if (!accessToken) return false;
  if (_isJwtExpired(accessToken) && (!refreshToken || _isJwtExpired(refreshToken))) {
    clearAuthSession();
    return false;
  }
  return true;
}

export function setAuthSession(data: {
  access_token: string;
  refresh_token?: string | null;
  username: string;
  org_id: string;
  role: string;
}): void {
  try {
    localStorage.setItem(KEY_ACCESS, data.access_token);
    if (data.refresh_token) localStorage.setItem(KEY_REFRESH, data.refresh_token);
    localStorage.setItem(
      KEY_USER,
      JSON.stringify({ username: data.username, org_id: data.org_id, role: data.role }),
    );
  } catch {
    // ignore storage quota errors
  }
}

export function clearAuthSession(): void {
  try {
    localStorage.removeItem(KEY_ACCESS);
    localStorage.removeItem(KEY_REFRESH);
    localStorage.removeItem(KEY_USER);
  } catch {
    // ignore
  }
}

function buildHeaders(extra: Record<string, string> = {}): Record<string, string> {
  const { accessToken, user } = getAuthSession();
  const h: Record<string, string> = {
    "Content-Type": "application/json",
    ...extra,
  };
  if (accessToken) {
    h["Authorization"] = `Bearer ${accessToken}`;
  } else if (EXPLICIT_ADMIN_TOKEN) {
    h["X-Admin-Token"] = EXPLICIT_ADMIN_TOKEN;
  }
  if (user?.username) {
    h["X-Reviewer"] = user.username;
  }
  if (user?.org_id) {
    h["X-Org-Id"] = user.org_id;
  }
  return h;
}

let inflightRefresh: Promise<boolean> | null = null;

async function tryRefreshToken(): Promise<boolean> {
  if (inflightRefresh) return inflightRefresh;
  const { refreshToken } = getAuthSession();
  if (!refreshToken) return false;

  inflightRefresh = (async () => {
    try {
      const r = await fetch(`${BASE}/api/v1/auth/refresh`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${refreshToken}`,
        },
      });
      if (!r.ok) {
        clearAuthSession();
        return false;
      }
      const data = await r.json();
      if (!data?.access_token) return false;
      setAuthSession(data);
      return true;
    } catch {
      return false;
    } finally {
      inflightRefresh = null;
    }
  })();
  return inflightRefresh;
}

async function request<T>(path: string, init: RequestInit = {}, retryOn401 = true): Promise<T> {
  const mergedHeaders = buildHeaders(
    (init.headers as Record<string, string> | undefined) || {},
  );
  const res = await fetch(`${BASE}${path}`, {
    ...init,
    headers: mergedHeaders,
  });

  if (res.status === 401 && retryOn401 && !path.startsWith("/api/v1/auth/")) {
    const refreshed = await tryRefreshToken();
    if (refreshed) {
      return request<T>(path, init, false);
    }
    clearAuthSession();
    if (typeof window !== "undefined") {
      window.dispatchEvent(new CustomEvent("dara:auth-expired"));
    }
  }

  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`;
    try {
      const body = await res.json();
      if (body?.detail) detail = String(body.detail);
    } catch {
      // ignore non-json error body
    }
    throw new Error(detail);
  }
  return res.json() as Promise<T>;
}

function get<T>(path: string): Promise<T> {
  return request<T>(path, { method: "GET" });
}

function post<T>(path: string, body: unknown = {}): Promise<T> {
  return request<T>(path, { method: "POST", body: JSON.stringify(body) });
}

function put<T>(path: string, body: unknown = {}): Promise<T> {
  return request<T>(path, { method: "PUT", body: JSON.stringify(body) });
}

function toQuery(params: Record<string, string | number | boolean | undefined>): string {
  const clean: Record<string, string> = {};
  Object.entries(params).forEach(([k, v]) => {
    if (v !== undefined && v !== "") clean[k] = String(v);
  });
  const q = new URLSearchParams(clean).toString();
  return q ? `?${q}` : "";
}

export const api = {
  // Auth
  login: async (username: string, password: string, org_id = "default") => {
    const data = await post<{
      access_token: string;
      refresh_token?: string;
      token_type: string;
      expires_in: number;
      username: string;
      org_id: string;
      role: string;
    }>("/api/v1/auth/login", { username, password, org_id });
    setAuthSession(data);
    return data;
  },
  logout: async () => {
    try {
      await post("/api/v1/auth/logout", {});
    } finally {
      clearAuthSession();
    }
  },
  me: () => get<AuthUser & { exp: number }>("/api/v1/auth/me"),

  // Health
  health: () => get<{ status: string }>("/health"),
  healthReady: () => get<{ ready: boolean; failing?: string[]; status?: string; checks?: Record<string, string> }>("/health/ready"),

  // Admin stats & analytics
  stats: () => get<StatsResponse>("/api/v1/admin/stats"),
  throughput: () =>
    get<{ buckets: Array<{ label: string; ingested: number; fixed: number }> }>("/api/v1/admin/throughput"),
  errorsByClass: () =>
    get<{ items: Array<{ class: string; count: number }> }>("/api/v1/admin/errors-by-class"),
  anomalies: (hours = 4) =>
    get<{ count: number; has_anomalies: boolean; items: Array<Record<string, unknown>> }>(
      `/api/v1/admin/anomalies?hours=${hours}`,
    ),
  confidenceTrend: (weeks = 8) =>
    get<{
      weeks: number;
      buckets: Array<{ week: string; total: number; accepted: number; acceptance_rate: number; avg_confidence: number }>;
    }>(`/api/v1/admin/confidence-trend?weeks=${weeks}`),
  search: (q: string) =>
    get<{ query: string; total: number; results: Array<Record<string, unknown>> }>(
      `/api/v1/admin/search${toQuery({ q })}`,
    ),

  // Errors & pipeline
  errors: (params: Record<string, string | number | boolean | undefined> = {}) =>
    get<{ total: number; page: number; page_size: number; items: AdminErrorItem[] }>(
      `/api/v1/admin/errors${toQuery(params)}`,
    ),
  errorDetail: (errorId: string) => get<AdminErrorItem>(`/api/v1/admin/errors/${errorId}`),
  analyseError: (errorId: string) =>
    post<{ status: string; error_id: string; task_id?: string }>(`/api/v1/admin/errors/${errorId}/analyse`, {}),
  pipeline: (errorId: string) => get<Record<string, unknown>>(`/api/v1/admin/pipeline/${errorId}`),

  // Fixes & HITL
  fixes: (params: Record<string, string | number | boolean | undefined> = {}) =>
    get<{ total: number; page: number; page_size: number; items: AdminFixItem[] }>(
      `/api/v1/admin/fixes${toQuery(params)}`,
    ),
  fixDetail: (fixId: string) => get<AdminFixItem>(`/api/v1/admin/fixes/${fixId}`),
  approveFix: (fixId: string, notes = "") =>
    post<{ status: string; fix_id: string; pr_url?: string | null }>(`/api/v1/fixes/${fixId}/approve`, {
      reviewer_notes: notes,
      create_pr: true,
    }),
  rejectFix: (fixId: string, reason: string) =>
    post<{ status: string; fix_id: string }>(`/api/v1/fixes/${fixId}/reject`, { reason }),
  fixValidation: (fixId: string) => get<Record<string, unknown>>(`/api/v1/fixes/${fixId}/validation`),

  // Patterns & Strategies & Policies
  patterns: () => get<{ count: number; items: AdminPatternItem[] }>("/api/v1/admin/patterns"),
  patternStats: () =>
    get<{
      total_patterns: number;
      active_patterns: number;
      inactive_patterns: number;
      promotion_candidates: number;
      avg_success_rate: number;
      avg_times_used: number;
    }>("/api/v1/admin/patterns/stats"),
  patternsPromote: (dryRun = false) =>
    post<{ status: string; promoted_count: number; promoted: Array<{ id: string; error_class: string }> }>(
      `/api/v1/admin/patterns/auto-promote?dry_run=${dryRun}`,
      {},
    ),
  strategies: () => get<{ total: number; items: AdminStrategyItem[] }>("/api/v1/admin/strategies"),
  policies: () => get<{ count: number; items: RepoPolicyItem[] }>("/api/v1/admin/policies"),
  upsertPolicy: (serviceName: string, body: Omit<RepoPolicyItem, "id" | "service_name">) =>
    put<{ status: string; policy: RepoPolicyItem }>(`/api/v1/admin/policies/${encodeURIComponent(serviceName)}`, body),
  reindex: () => post<{ task_id: string; status: string }>("/api/v1/admin/reindex", {}),

  // Audit
  audit: (params: Record<string, string | number | boolean | undefined> = {}) =>
    get<{ count: number; items: AdminAuditItem[] }>(`/api/v1/admin/audit${toQuery(params)}`),

  // Traces & Topology
  topology: () => get<{ edges: TopologyEdgeItem[] }>("/api/v1/topology"),
  traces: (params: Record<string, string | number | boolean | undefined> = {}) =>
    get<{ traces: TraceItem[] }>(`/api/v1/traces${toQuery(params)}`),

  // Authenticated SSE subscription via fetch stream (supports Authorization Bearer header)
  subscribeEvents: (
    onEvent: (ev: DaraSseEvent) => void,
    onError?: (err: Error) => void,
  ): (() => void) => {
    const controller = new AbortController();
    let stopped = false;

    const connect = async (retryAuth = true) => {
      try {
        const res = await fetch(`${BASE}/api/v1/events/stream`, {
          method: "GET",
          headers: buildHeaders({ Accept: "text/event-stream" }),
          signal: controller.signal,
        });
        if (res.status === 401 && retryAuth) {
          const refreshed = await tryRefreshToken();
          if (refreshed && !stopped) {
            await connect(false);
            return;
          }
          clearAuthSession();
          if (typeof window !== "undefined") {
            window.dispatchEvent(new CustomEvent("dara:auth-expired"));
          }
          throw new Error("SSE stream unauthorized: 401");
        }
        if (!res.ok || !res.body) {
          throw new Error(`SSE stream failed: ${res.status}`);
        }
        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";

        while (!stopped) {
          const { value, done } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          const frames = buffer.split("\n\n");
          buffer = frames.pop() || "";

          for (const frame of frames) {
            const line = frame
              .split("\n")
              .find((l) => l.startsWith("data:"));
            if (!line) continue;
            const rawJson = line.slice(5).trim();
            if (!rawJson) continue;
            try {
              onEvent(JSON.parse(rawJson) as DaraSseEvent);
            } catch {
              // ignore heartbeat or non-json frames
            }
          }
        }
      } catch (err) {
        if (!stopped && !controller.signal.aborted) {
          onError?.(err instanceof Error ? err : new Error(String(err)));
        }
      }
    };

    void connect();
    return () => {
      stopped = true;
      controller.abort();
    };
  },
};
