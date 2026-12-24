"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import {
  errorMessage,
  fmtMs,
  fmtUsd,
  getAnalytics,
  getProviders,
  resetProvider,
  setChaos,
  type Analytics,
  type ProviderState,
} from "@/lib/api";
import { Card, ErrorBanner, PageHeader, btnGhost, tdCls, thCls } from "@/components/ui";

function StatCard({
  label,
  value,
  sub,
  testId,
  accent,
}: {
  label: string;
  value: string;
  sub?: string;
  testId: string;
  accent?: string;
}) {
  return (
    <div data-testid={testId} className="rounded-xl border border-edge bg-panel p-4">
      <p className="text-[11px] font-semibold uppercase tracking-wider text-zinc-500">{label}</p>
      <p className={`mt-1.5 text-2xl font-semibold tabular-nums ${accent ?? "text-zinc-50"}`}>{value}</p>
      {sub ? <p className="mt-0.5 text-xs text-zinc-500">{sub}</p> : null}
    </div>
  );
}

function stateBadge(state: string) {
  const s = state.toLowerCase();
  if (s === "closed" || s === "healthy" || s === "ok")
    return "border-emerald-900 bg-emerald-950/60 text-emerald-300";
  if (s === "open") return "border-red-900 bg-red-950/60 text-red-300";
  if (s.includes("half")) return "border-amber-900 bg-amber-950/60 text-amber-300";
  return "border-zinc-700 bg-zinc-800 text-zinc-300";
}

export default function OverviewPage() {
  const [data, setData] = useState<Analytics | null>(null);
  const [providers, setProviders] = useState<ProviderState[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [updatedAt, setUpdatedAt] = useState<string | null>(null);
  const mounted = useRef(true);

  const refresh = useCallback(async () => {
    try {
      const [analytics, provs] = await Promise.allSettled([
        getAnalytics(),
        getProviders(),
      ]);
      if (!mounted.current) return;
      if (analytics.status === "fulfilled") {
        setData(analytics.value);
        setError(null);
        setUpdatedAt(new Date().toLocaleTimeString());
        if (provs.status === "fulfilled") setProviders(provs.value);
        else setProviders(analytics.value.providers ?? []);
      } else {
        setError(errorMessage(analytics.reason));
      }
    } catch (err) {
      if (mounted.current) setError(errorMessage(err));
    }
  }, []);

  useEffect(() => {
    mounted.current = true;
    void refresh();
    const id = setInterval(() => void refresh(), 5000);
    return () => {
      mounted.current = false;
      clearInterval(id);
    };
  }, [refresh]);

  async function onChaos(p: ProviderState) {
    const next = !(p.chaos_enabled ?? false);
    setBusy(`chaos-${p.name}`);
    try {
      const r = await setChaos(p.name, next);
      setProviders((prev) =>
        prev.map((x) => (x.name === p.name ? { ...x, chaos_enabled: r.chaos_enabled } : x)),
      );
      await refresh();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(null);
    }
  }

  async function onReset(p: ProviderState) {
    setBusy(`reset-${p.name}`);
    try {
      await resetProvider(p.name);
      await refresh();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(null);
    }
  }

  const total = data?.total_requests ?? 0;
  const l1 = data?.l1_hits ?? 0;
  const l2 = data?.l2_hits ?? 0;
  const misses = data?.misses ?? 0;
  const bypasses = data?.bypasses ?? 0;
  const hitPct = Math.round((data?.hit_ratio ?? 0) * 1000) / 10;
  const seg = (n: number) => (total > 0 ? (n / total) * 100 : 0);

  return (
    <div>
      <div className="flex flex-wrap items-start justify-between gap-3">
        <PageHeader
          title="Overview"
          sub="Live gateway analytics from /admin/analytics, refreshed every 5 seconds."
        />
        <div className="flex items-center gap-3">
          {updatedAt ? (
            <span data-testid="overview-updated" className="text-xs text-zinc-500">
              Updated {updatedAt}
            </span>
          ) : null}
          <button type="button" data-testid="overview-refresh" onClick={() => void refresh()} className={btnGhost}>
            Refresh now
          </button>
        </div>
      </div>

      {error ? (
        <div className="mb-5">
          <ErrorBanner message={error} testId="overview-error" />
        </div>
      ) : null}

      {!data && !error ? (
        <p data-testid="overview-loading" className="text-sm text-zinc-400">
          Loading analytics…
        </p>
      ) : null}

      {data ? (
        <>
          <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
            <StatCard label="Total Requests" value={String(total)} testId="stat-total-requests" sub={`${bypasses} bypassed`} />
            <StatCard label="Hit Ratio" value={`${hitPct}%`} testId="stat-hit-ratio" sub={`${l1 + l2} of ${total} served from cache`} accent="text-sky-300" />
            <StatCard label="USD Saved" value={fmtUsd(data.cost_saved_usd)} testId="stat-cost-saved" sub="cost avoided on cache hits" accent="text-emerald-300" />
            <StatCard label="USD Spent" value={fmtUsd(data.cost_spent_usd)} testId="stat-cost-spent" sub="upstream provider cost" accent="text-amber-300" />
          </div>

          <div className="mt-3 grid grid-cols-2 gap-3 lg:grid-cols-4">
            <StatCard label="L1 Exact Hits" value={String(l1)} testId="stat-l1-hits" accent="text-emerald-300" />
            <StatCard label="L2 Semantic Hits" value={String(l2)} testId="stat-l2-hits" accent="text-sky-300" />
            <StatCard label="Misses (Upstream)" value={String(misses)} testId="stat-misses" accent="text-amber-300" />
            <StatCard label="Bypasses" value={String(bypasses)} testId="stat-bypasses" accent="text-zinc-300" />
          </div>

          <Card title="Request mix" testId="request-mix" className="mt-3">
            {total === 0 ? (
              <p className="text-sm text-zinc-500">
                No requests yet. Send one from the Playground and it will appear here.
              </p>
            ) : (
              <>
                <div className="flex h-4 w-full overflow-hidden rounded-full bg-zinc-800" role="img" aria-label={`L1 ${l1}, L2 ${l2}, misses ${misses}, bypasses ${bypasses}`}>
                  <div className="bg-emerald-500" style={{ width: `${seg(l1)}%` }} />
                  <div className="bg-sky-500" style={{ width: `${seg(l2)}%` }} />
                  <div className="bg-amber-500" style={{ width: `${seg(misses)}%` }} />
                  <div className="bg-zinc-500" style={{ width: `${seg(bypasses)}%` }} />
                </div>
                <ul className="mt-3 flex flex-wrap gap-x-5 gap-y-1 text-xs text-zinc-400">
                  <li><span className="mr-1.5 inline-block h-2 w-2 rounded-sm bg-emerald-500" />L1 exact · {l1}</li>
                  <li><span className="mr-1.5 inline-block h-2 w-2 rounded-sm bg-sky-500" />L2 semantic · {l2}</li>
                  <li><span className="mr-1.5 inline-block h-2 w-2 rounded-sm bg-amber-500" />Upstream · {misses}</li>
                  <li><span className="mr-1.5 inline-block h-2 w-2 rounded-sm bg-zinc-500" />Bypass · {bypasses}</li>
                </ul>
              </>
            )}
          </Card>

          <div className="mt-3 grid gap-3 lg:grid-cols-2">
            <Card title="Latency (ms)" testId="latency-table">
              <div className="overflow-x-auto">
                <table className="w-full border-collapse">
                  <thead>
                    <tr className="border-b border-edge">
                      <th className={thCls}>Path</th>
                      <th className={thCls}>p50</th>
                      <th className={thCls}>p95</th>
                      <th className={thCls}>p95 bar</th>
                    </tr>
                  </thead>
                  <tbody>
                    {(
                      [
                        ["Uncached (upstream)", data.latency_ms.uncached, "bg-amber-500"],
                        ["L1 exact hit", data.latency_ms.l1, "bg-emerald-500"],
                        ["L2 semantic hit", data.latency_ms.l2, "bg-sky-500"],
                      ] as const
                    ).map(([label, stat, color]) => {
                      const max = Math.max(
                        data.latency_ms.uncached.p95,
                        data.latency_ms.l1.p95,
                        data.latency_ms.l2.p95,
                        1,
                      );
                      return (
                        <tr key={label} className="border-b border-edge/60 last:border-0">
                          <td className={tdCls}>{label}</td>
                          <td className={`${tdCls} tabular-nums`}>{fmtMs(stat?.p50)}</td>
                          <td className={`${tdCls} tabular-nums`}>{fmtMs(stat?.p95)}</td>
                          <td className={tdCls}>
                            <div className="h-2 w-28 rounded-full bg-zinc-800">
                              <div
                                className={`h-2 rounded-full ${color}`}
                                style={{ width: `${Math.min(100, ((stat?.p95 ?? 0) / max) * 100)}%` }}
                              />
                            </div>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </Card>

            <Card title="Providers · circuit breakers" testId="providers-panel">
              {providers.length === 0 ? (
                <p className="text-sm text-zinc-500">No providers reported by the backend.</p>
              ) : (
                <ul className="divide-y divide-edge/60">
                  {providers.map((p) => (
                    <li
                      key={p.name}
                      data-testid={`provider-${p.name}`}
                      className="flex flex-wrap items-center gap-x-3 gap-y-2 py-3 first:pt-0 last:pb-0"
                    >
                      <span className="min-w-20 font-mono text-sm text-zinc-100">{p.name}</span>
                      <span
                        data-testid={`provider-state-${p.name}`}
                        className={`rounded-full border px-2 py-0.5 text-[11px] font-medium ${stateBadge(p.state)}`}
                      >
                        {p.state}
                      </span>
                      <span className="text-xs text-zinc-500">
                        {p.successes} ok · {p.failures} failed
                      </span>
                      {p.chaos_enabled ? (
                        <span className="rounded-full border border-red-900 bg-red-950/60 px-2 py-0.5 text-[11px] font-medium text-red-300">
                          chaos on
                        </span>
                      ) : null}
                      <span className="ml-auto flex gap-2">
                        <button
                          type="button"
                          data-testid={`chaos-toggle-${p.name}`}
                          disabled={busy !== null}
                          onClick={() => void onChaos(p)}
                          className={btnGhost}
                        >
                          {busy === `chaos-${p.name}`
                            ? "…"
                            : p.chaos_enabled
                              ? "Disable chaos"
                              : "Enable chaos"}
                        </button>
                        <button
                          type="button"
                          data-testid={`provider-reset-${p.name}`}
                          disabled={busy !== null}
                          onClick={() => void onReset(p)}
                          className={btnGhost}
                        >
                          {busy === `reset-${p.name}` ? "…" : "Reset"}
                        </button>
                      </span>
                    </li>
                  ))}
                </ul>
              )}
              <p className="mt-3 text-xs text-zinc-600">
                Chaos makes a provider fail on purpose so you can watch the breaker
                open (after 3 consecutive failures) and traffic fail over. Reset
                closes the breaker immediately.
              </p>
            </Card>
          </div>
        </>
      ) : null}
    </div>
  );
}
