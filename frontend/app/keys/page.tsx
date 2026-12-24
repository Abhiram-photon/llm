"use client";

import { useCallback, useEffect, useState } from "react";
import {
  createKey,
  errorMessage,
  fmtDate,
  getKeys,
  fmtUsd,
  revokeKey,
  type ApiKeyRecord,
} from "@/lib/api";
import { Card, ErrorBanner, PageHeader, btnGhost, btnPrimary, inputCls, labelCls, tdCls, thCls } from "@/components/ui";

export default function KeysPage() {
  const [keys, setKeys] = useState<ApiKeyRecord[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [name, setName] = useState("");
  const [tenant, setTenant] = useState("demo");
  const [rpm, setRpm] = useState("60");
  const [tpm, setTpm] = useState("100000");
  const [budget, setBudget] = useState("100000");
  const [usd, setUsd] = useState("10");
  const [creating, setCreating] = useState(false);
  const [revoking, setRevoking] = useState<string | number | null>(null);
  const [plaintext, setPlaintext] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);

  const refresh = useCallback(async () => {
    try {
      setKeys(await getKeys());
      setError(null);
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  async function onCreate(e: React.FormEvent) {
    e.preventDefault();
    if (!name.trim() || creating) return;
    setCreating(true);
    setPlaintext(null);
    setCopied(false);
    try {
      const created = await createKey({
        name: name.trim(),
        tenant_id: tenant.trim() || undefined,
        rpm_limit: rpm ? Number(rpm) : undefined,
        tpm_limit: tpm ? Number(tpm) : undefined,
        token_budget_daily: budget ? Number(budget) : undefined,
        daily_usd_budget: usd ? Number(usd) : undefined,
      });
      setPlaintext(created.api_key);
      setName("");
      await refresh();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setCreating(false);
    }
  }

  async function onRevoke(k: ApiKeyRecord) {
    setRevoking(k.id);
    try {
      await revokeKey(k.id);
      await refresh();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setRevoking(null);
    }
  }

  async function copyPlaintext() {
    if (!plaintext) return;
    try {
      await navigator.clipboard.writeText(plaintext);
      setCopied(true);
    } catch {
      setCopied(false);
    }
  }

  return (
    <div>
      <PageHeader
        title="API Keys"
        sub="Per-tenant keys with RPM rate limits and daily token budgets. Plaintext is shown once at creation."
      />
      {error ? (
        <div className="mb-5"><ErrorBanner message={error} testId="keys-error" /></div>
      ) : null}

      {plaintext ? (
        <div
          data-testid="key-plaintext-banner"
          role="status"
          className="mb-5 rounded-xl border border-emerald-900/70 bg-emerald-950/40 px-4 py-3"
        >
          <p className="text-sm font-medium text-emerald-300">
            Key created — copy it now, it will not be shown again.
          </p>
          <div className="mt-2 flex flex-wrap items-center gap-2">
            <code data-testid="key-plaintext" className="break-all rounded-md bg-zinc-950 px-3 py-2 font-mono text-sm text-emerald-200">
              {plaintext}
            </code>
            <button type="button" data-testid="key-copy" onClick={() => void copyPlaintext()} className={btnGhost}>
              {copied ? "Copied" : "Copy"}
            </button>
            <button type="button" data-testid="key-plaintext-dismiss" onClick={() => setPlaintext(null)} className={btnGhost}>
              Dismiss
            </button>
          </div>
        </div>
      ) : null}

      <div className="grid gap-3 lg:grid-cols-[340px_1fr]">
        <Card title="Create key" testId="key-create-card">
          <form onSubmit={(e) => void onCreate(e)}>
            <label className={labelCls} htmlFor="key-name">Name</label>
            <input
              id="key-name"
              data-testid="key-create-name"
              value={name}
              onChange={(e) => setName(e.target.value)}
              className={inputCls}
              placeholder="e.g. staging-app"
              required
            />
            <div className="mt-4">
              <label className={labelCls} htmlFor="key-tenant">Tenant</label>
              <input
                id="key-tenant"
                data-testid="key-create-tenant"
                value={tenant}
                onChange={(e) => setTenant(e.target.value)}
                className={inputCls}
                placeholder="demo"
              />
            </div>
            <div className="mt-4 grid grid-cols-2 gap-3">
              <div>
                <label className={labelCls} htmlFor="key-rpm">RPM limit</label>
                <input
                  id="key-rpm"
                  data-testid="key-create-rpm"
                  type="number" min={1}
                  value={rpm}
                  onChange={(e) => setRpm(e.target.value)}
                  className={inputCls}
                />
              </div>
              <div>
                <label className={labelCls} htmlFor="key-tpm">TPM limit</label>
                <input
                  id="key-tpm"
                  data-testid="key-create-tpm"
                  type="number" min={0}
                  value={tpm}
                  onChange={(e) => setTpm(e.target.value)}
                  className={inputCls}
                />
              </div>
              <div>
                <label className={labelCls} htmlFor="key-usd">USD budget / day</label>
                <input
                  id="key-usd"
                  data-testid="key-create-usd"
                  type="number" min={0} step="any"
                  value={usd}
                  onChange={(e) => setUsd(e.target.value)}
                  className={inputCls}
                />
              </div>
              <div>
                <label className={labelCls} htmlFor="key-budget">Token budget / day</label>
                <input
                  id="key-budget"
                  data-testid="key-create-budget"
                  type="number" min={1}
                  value={budget}
                  onChange={(e) => setBudget(e.target.value)}
                  className={inputCls}
                />
              </div>
            </div>
            <button
              type="submit"
              data-testid="key-create-submit"
              disabled={creating || !name.trim()}
              className={`${btnPrimary} mt-5 w-full`}
            >
              {creating ? "Creating…" : "Create key"}
            </button>
          </form>
        </Card>

        <Card title={`Keys (${keys.length})`} testId="keys-table-card">
          {loading ? (
            <p data-testid="keys-loading" className="text-sm text-zinc-400">Loading keys…</p>
          ) : keys.length === 0 ? (
            <p data-testid="keys-empty" className="text-sm text-zinc-500">
              No keys returned by the backend. Create one with the form.
            </p>
          ) : (
            <div className="overflow-x-auto">
              <table data-testid="keys-table" className="w-full border-collapse">
                <thead>
                  <tr className="border-b border-edge">
                    <th className={thCls}>Name</th>
                    <th className={thCls}>Tenant</th>
                    <th className={thCls}>Prefix</th>
                    <th className={thCls}>RPM</th>
                    <th className={thCls}>TPM</th>
                    <th className={thCls}>USD / day</th>
                    <th className={thCls}>Tokens today</th>
                    <th className={thCls}>Status</th>
                    <th className={thCls}>Created</th>
                    <th className={thCls}>Action</th>
                  </tr>
                </thead>
                <tbody>
                  {keys.map((k) => {
                    const pct =
                      k.token_budget_daily > 0
                        ? Math.min(100, (k.tokens_used_today / k.token_budget_daily) * 100)
                        : 0;
                    return (
                      <tr key={String(k.id)} data-testid={`key-row-${k.id}`} className="border-b border-edge/60 last:border-0">
                        <td className={`${tdCls} font-medium text-zinc-100`}>{k.name}</td>
                        <td className={tdCls}>{k.tenant_id}</td>
                        <td className={`${tdCls} font-mono text-xs`}>{k.key_prefix}…</td>
                        <td className={`${tdCls} tabular-nums`}>{k.rpm_limit}</td>
                        <td className={`${tdCls} tabular-nums`}>{k.tpm_limit?.toLocaleString() ?? "-"}</td>
                        <td className={`${tdCls} tabular-nums`}>{fmtUsd(k.daily_usd_budget)}</td>
                        <td className={tdCls}>
                          <span className="tabular-nums">
                            {k.tokens_used_today.toLocaleString()} / {k.token_budget_daily.toLocaleString()}
                          </span>
                          <span className="mt-1 block h-1.5 w-24 rounded-full bg-zinc-800">
                            <span
                              className={`block h-1.5 rounded-full ${pct > 90 ? "bg-red-500" : pct > 70 ? "bg-amber-500" : "bg-sky-500"}`}
                              style={{ width: `${pct}%` }}
                            />
                          </span>
                        </td>
                        <td className={tdCls}>
                          <span
                            data-testid={`key-status-${k.id}`}
                            className={`rounded-full border px-2 py-0.5 text-[11px] font-medium ${
                              k.revoked
                                ? "border-red-900 bg-red-950/60 text-red-300"
                                : "border-emerald-900 bg-emerald-950/60 text-emerald-300"
                            }`}
                          >
                            {k.revoked ? "revoked" : "active"}
                          </span>
                        </td>
                        <td className={`${tdCls} whitespace-nowrap text-xs text-zinc-500`}>{fmtDate(k.created_at)}</td>
                        <td className={tdCls}>
                          {k.revoked ? (
                            <span className="text-xs text-zinc-600">—</span>
                          ) : (
                            <button
                              type="button"
                              data-testid={`key-revoke-${k.id}`}
                              disabled={revoking !== null}
                              onClick={() => void onRevoke(k)}
                              className="rounded-md border border-red-900/70 bg-red-950/40 px-3 py-1.5 text-xs font-medium text-red-300 transition-colors hover:bg-red-950 disabled:opacity-50"
                            >
                              {revoking === k.id ? "Revoking…" : "Revoke"}
                            </button>
                          )}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </Card>
      </div>
    </div>
  );
}
