"use client";

import { useCallback, useEffect, useState } from "react";
import {
  errorMessage,
  fmtDate,
  fmtMs,
  fmtUsd,
  getAudit,
  getCacheEntries,
  purgeCache,
  type AuditEntry,
  type CacheEntry,
} from "@/lib/api";
import { Card, ErrorBanner, PageHeader, btnGhost, inputCls, labelCls, tdCls, thCls } from "@/components/ui";

function auditBadge(status: string) {
  switch (status) {
    case "HIT-L1":
      return "border-emerald-900 bg-emerald-950/60 text-emerald-300";
    case "HIT-L2":
      return "border-sky-900 bg-sky-950/60 text-sky-300";
    case "BYPASS":
      return "border-zinc-700 bg-zinc-800 text-zinc-300";
    default:
      return "border-amber-900 bg-amber-950/60 text-amber-300";
  }
}

function fmtTtl(seconds: number): string {
  if (!Number.isFinite(seconds)) return "—";
  if (seconds < 60) return `${Math.round(seconds)}s`;
  if (seconds < 3600) return `${Math.round(seconds / 60)}m`;
  return `${(seconds / 3600).toFixed(1)}h`;
}

export default function ExplorerPage() {
  const [entries, setEntries] = useState<CacheEntry[]>([]);
  const [audit, setAudit] = useState<AuditEntry[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [tenant, setTenant] = useState("");
  const [purging, setPurging] = useState(false);
  const [purgeMsg, setPurgeMsg] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    const [e, a] = await Promise.allSettled([getCacheEntries(50), getAudit(50)]);
    if (e.status === "fulfilled") setEntries(e.value);
    if (a.status === "fulfilled") setAudit(a.value);
    if (e.status === "rejected" && a.status === "rejected") {
      setError(errorMessage(e.reason));
    } else if (e.status === "rejected") {
      setError(errorMessage(e.reason));
    } else if (a.status === "rejected") {
      setError(errorMessage(a.reason));
    } else {
      setError(null);
    }
    setLoading(false);
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  async function onPurge() {
    if (purging) return;
    setPurging(true);
    setPurgeMsg(null);
    try {
      const r = await purgeCache(tenant.trim() || undefined);
      setPurgeMsg(
        `Purged ${r.purged} ${r.purged === 1 ? "entry" : "entries"}${tenant.trim() ? ` for tenant "${tenant.trim()}"` : " (all tenants)"}.`,
      );
      await refresh();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setPurging(false);
    }
  }

  return (
    <div>
      <div className="flex flex-wrap items-start justify-between gap-3">
        <PageHeader
          title="Cache Explorer"
          sub="Live cache entries and the request audit log from the admin API."
        />
        <button type="button" data-testid="explorer-refresh" onClick={() => void refresh()} className={btnGhost}>
          Refresh
        </button>
      </div>

      {error ? (
        <div className="mb-5"><ErrorBanner message={error} testId="explorer-error" /></div>
      ) : null}
      {purgeMsg ? (
        <div
          data-testid="purge-result"
          role="status"
          className="mb-5 rounded-xl border border-emerald-900/70 bg-emerald-950/40 px-4 py-3 text-sm text-emerald-300"
        >
          {purgeMsg}
        </div>
      ) : null}

      <Card title="Purge cache" testId="purge-card" className="mb-3">
        <div className="flex flex-wrap items-end gap-3">
          <div className="min-w-56 flex-1 sm:max-w-xs">
            <label className={labelCls} htmlFor="purge-tenant">
              Tenant (leave empty to purge all)
            </label>
            <input
              id="purge-tenant"
              data-testid="purge-tenant"
              value={tenant}
              onChange={(e) => setTenant(e.target.value)}
              className={inputCls}
              placeholder="demo"
            />
          </div>
          <button
            type="button"
            data-testid="cache-purge"
            disabled={purging}
            onClick={() => void onPurge()}
            className="rounded-md border border-red-900/70 bg-red-950/40 px-4 py-2 text-sm font-medium text-red-300 transition-colors hover:bg-red-950 disabled:opacity-50"
          >
            {purging ? "Purging…" : tenant.trim() ? `Purge tenant "${tenant.trim()}"` : "Purge all entries"}
          </button>
        </div>
      </Card>

      <Card title={`Cache entries (${entries.length})`} testId="cache-entries-card" className="mb-3">
        {loading ? (
          <p data-testid="entries-loading" className="text-sm text-zinc-400">Loading entries…</p>
        ) : entries.length === 0 ? (
          <p data-testid="entries-empty" className="text-sm text-zinc-500">
            Cache is empty. Send a request from the Playground (without bypass) to fill it.
          </p>
        ) : (
          <div className="overflow-x-auto">
            <table data-testid="cache-entries-table" className="w-full border-collapse">
              <thead>
                <tr className="border-b border-edge">
                  <th className={thCls}>Key</th>
                  <th className={thCls}>Tenant</th>
                  <th className={thCls}>Model</th>
                  <th className={thCls}>Prompt version</th>
                  <th className={thCls}>Preview</th>
                  <th className={thCls}>Created</th>
                  <th className={thCls}>TTL left</th>
                </tr>
              </thead>
              <tbody>
                {entries.map((e) => (
                  <tr key={e.key} data-testid="cache-entry-row" className="border-b border-edge/60 last:border-0">
                    <td className={`${tdCls} max-w-44 truncate font-mono text-xs`} title={e.key}>{e.key}</td>
                    <td className={tdCls}>{e.tenant_id}</td>
                    <td className={`${tdCls} font-mono text-xs`}>{e.model}</td>
                    <td className={`${tdCls} font-mono text-xs`}>{e.prompt_version}</td>
                    <td className={`${tdCls} max-w-72 truncate`} title={e.preview}>{e.preview}</td>
                    <td className={`${tdCls} whitespace-nowrap text-xs text-zinc-500`}>{fmtDate(e.created_at)}</td>
                    <td className={`${tdCls} tabular-nums`}>{fmtTtl(e.ttl_remaining)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>

      <Card title={`Audit log (${audit.length})`} testId="audit-card">
        {loading ? (
          <p data-testid="audit-loading" className="text-sm text-zinc-400">Loading audit log…</p>
        ) : audit.length === 0 ? (
          <p data-testid="audit-empty" className="text-sm text-zinc-500">
            No requests audited yet.
          </p>
        ) : (
          <div className="overflow-x-auto">
            <table data-testid="audit-table" className="w-full border-collapse">
              <thead>
                <tr className="border-b border-edge">
                  <th className={thCls}>Request</th>
                  <th className={thCls}>Tenant</th>
                  <th className={thCls}>Model</th>
                  <th className={thCls}>Cache</th>
                  <th className={thCls}>Provider</th>
                  <th className={thCls}>Latency</th>
                  <th className={thCls}>Tokens</th>
                  <th className={thCls}>Cost</th>
                  <th className={thCls}>Saved</th>
                  <th className={thCls}>Time</th>
                </tr>
              </thead>
              <tbody>
                {audit.map((a) => (
                  <tr key={a.request_id} data-testid="audit-row" className="border-b border-edge/60 last:border-0">
                    <td className={`${tdCls} max-w-32 truncate font-mono text-xs`} title={a.request_id}>{a.request_id}</td>
                    <td className={tdCls}>{a.tenant_id}</td>
                    <td className={`${tdCls} font-mono text-xs`}>{a.model}</td>
                    <td className={tdCls}>
                      <span className={`rounded-full border px-2 py-0.5 text-[11px] font-medium ${auditBadge(a.cache_status)}`}>
                        {a.cache_status}
                      </span>
                    </td>
                    <td className={tdCls}>{a.provider}</td>
                    <td className={`${tdCls} tabular-nums`}>{fmtMs(a.latency_ms)}</td>
                    <td className={`${tdCls} tabular-nums`}>
                      {a.prompt_tokens}+{a.completion_tokens}
                    </td>
                    <td className={`${tdCls} tabular-nums`}>{fmtUsd(a.cost_usd)}</td>
                    <td className={`${tdCls} tabular-nums text-emerald-300`}>{fmtUsd(a.cost_saved_usd)}</td>
                    <td className={`${tdCls} whitespace-nowrap text-xs text-zinc-500`}>{fmtDate(a.created_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>
    </div>
  );
}
