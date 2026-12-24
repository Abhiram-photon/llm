export const API_URL =
  process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";
export const ADMIN_TOKEN =
  process.env.NEXT_PUBLIC_ADMIN_TOKEN ?? "dev-admin-token";
export const DEMO_KEY =
  process.env.NEXT_PUBLIC_DEMO_KEY ?? "sk-demo-local-key-0001";

export const MODELS = [
  "mock-llm",
  "gpt-4o-mini",
  "gemini-1.5-flash",
  "llama-3.1-8b-instant",
] as const;

export interface LatencyStat {
  p50: number;
  p95: number;
}

export interface ProviderState {
  name: string;
  state: string;
  failures: number;
  successes: number;
  chaos_enabled?: boolean;
}

export interface Analytics {
  total_requests: number;
  l1_hits: number;
  l2_hits: number;
  misses: number;
  bypasses: number;
  hit_ratio: number;
  cost_saved_usd: number;
  cost_spent_usd: number;
  latency_ms: {
    uncached: LatencyStat;
    l1: LatencyStat;
    l2: LatencyStat;
  };
  providers: ProviderState[];
}

export interface ApiKeyRecord {
  id: string | number;
  name: string;
  tenant_id: string;
  key_prefix: string;
  rpm_limit: number;
  tpm_limit: number;
  token_budget_daily: number;
  daily_usd_budget: number;
  tokens_used_today: number;
  revoked: boolean;
  created_at: string;
}

export interface CreatedKey extends ApiKeyRecord {
  api_key: string;
}

export interface CacheEntry {
  key: string;
  tenant_id: string;
  model: string;
  prompt_version: string;
  preview: string;
  created_at: string;
  ttl_remaining: number;
}

export interface AuditEntry {
  request_id: string;
  tenant_id: string;
  model: string;
  cache_status: string;
  provider: string;
  latency_ms: number;
  prompt_tokens: number;
  completion_tokens: number;
  cost_usd: number;
  cost_saved_usd: number;
  created_at: string;
}

async function parseError(res: Response): Promise<string> {
  let detail = "";
  try {
    const body = (await res.clone().json()) as {
      detail?: string;
      error?: { message?: string } | string;
      message?: string;
    };
    if (typeof body.detail === "string") detail = body.detail;
    else if (typeof body.error === "string") detail = body.error;
    else if (body.error?.message) detail = body.error.message;
    else if (body.message) detail = body.message;
  } catch {
    try {
      detail = await res.text();
    } catch {
      detail = "";
    }
  }
  return `HTTP ${res.status}${detail ? `: ${detail}` : ""}`;
}

export async function adminFetch<T>(
  path: string,
  init: RequestInit = {},
): Promise<T> {
  const res = await fetch(`${API_URL}${path}`, {
    ...init,
    headers: {
      "Content-Type": "application/json",
      "X-Admin-Token": ADMIN_TOKEN,
      ...(init.headers ?? {}),
    },
    cache: "no-store",
  });
  if (!res.ok) throw new Error(await parseError(res));
  return (await res.json()) as T;
}

export const getAnalytics = () => adminFetch<Analytics>("/admin/analytics");
export const getProviders = () =>
  adminFetch<ProviderState[]>("/admin/providers");
export const setChaos = (name: string, enabled: boolean) =>
  adminFetch<{ name: string; chaos_enabled: boolean }>(
    `/admin/providers/${encodeURIComponent(name)}/chaos`,
    { method: "POST", body: JSON.stringify({ enabled }) },
  );
export const resetProvider = (name: string) =>
  adminFetch<{ name: string; state: string }>(
    `/admin/providers/${encodeURIComponent(name)}/reset`,
    { method: "POST", body: JSON.stringify({}) },
  );
export const getKeys = () => adminFetch<ApiKeyRecord[]>("/admin/keys");
export const createKey = (body: {
  name: string;
  tenant_id?: string;
  rpm_limit?: number;
  tpm_limit?: number;
  token_budget_daily?: number;
  daily_usd_budget?: number;
}) =>
  adminFetch<CreatedKey>("/admin/keys", {
    method: "POST",
    body: JSON.stringify(body),
  });
export const revokeKey = (id: string | number) =>
  adminFetch<{ revoked: boolean }>(`/admin/keys/${encodeURIComponent(String(id))}`, {
    method: "DELETE",
  });
export const getCacheEntries = (limit = 50) =>
  adminFetch<CacheEntry[]>(`/admin/cache/entries?limit=${limit}`);
export const purgeCache = (tenantId?: string) =>
  adminFetch<{ purged: number }>("/admin/cache/purge", {
    method: "POST",
    body: JSON.stringify(tenantId ? { tenant_id: tenantId } : {}),
  });
export const getAudit = (limit = 50) =>
  adminFetch<AuditEntry[]>(`/admin/audit?limit=${limit}`);

export function fmtUsd(n: number | undefined | null): string {
  if (n === undefined || n === null || Number.isNaN(n)) return "$0.0000";
  return `$${n.toFixed(4)}`;
}

export function fmtMs(n: number | undefined | null): string {
  if (n === undefined || n === null || Number.isNaN(n)) return "—";
  return `${Math.round(n)} ms`;
}

export function fmtDate(s: string | undefined | null): string {
  if (!s) return "—";
  const d = new Date(s);
  return Number.isNaN(d.getTime()) ? s : d.toLocaleString();
}

export function errorMessage(err: unknown): string {
  if (err instanceof TypeError) {
    return `Cannot reach backend at ${API_URL}. Is the gateway running? (${err.message})`;
  }
  return err instanceof Error ? err.message : String(err);
}
