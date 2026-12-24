"use client";

import { useRef, useState } from "react";
import { API_URL, DEMO_KEY, MODELS, errorMessage, fmtUsd } from "@/lib/api";
import { Card, ErrorBanner, PageHeader, btnPrimary, inputCls, labelCls } from "@/components/ui";

interface RunResult {
  id: number;
  prompt: string;
  model: string;
  content: string;
  cacheStatus: string;
  similarity: string | null;
  provider: string | null;
  latencyMs: number | null;
  costSavedUsd: number | null;
  requestId: string | null;
  usage: { prompt_tokens: number; completion_tokens: number; total_tokens: number } | null;
  streamed: boolean;
  at: string;
}

function statusBadge(status: string, similarity: string | null) {
  switch (status) {
    case "HIT-L1":
      return { label: "L1 Exact Hit", cls: "border-emerald-900 bg-emerald-950/60 text-emerald-300" };
    case "HIT-L2":
      return {
        label: `L2 Semantic Hit${similarity ? ` · similarity ${Number(similarity).toFixed(3)}` : ""}`,
        cls: "border-sky-900 bg-sky-950/60 text-sky-300",
      };
    case "BYPASS":
      return { label: "Bypass", cls: "border-zinc-700 bg-zinc-800 text-zinc-300" };
    default:
      return { label: "Upstream (Miss)", cls: "border-amber-900 bg-amber-950/60 text-amber-300" };
  }
}

export default function PlaygroundPage() {
  const [prompt, setPrompt] = useState("What is semantic caching in one sentence?");
  const [model, setModel] = useState<string>("mock-llm");
  const [temperature, setTemperature] = useState(0.7);
  const [threshold, setThreshold] = useState(0.94);
  const [bypass, setBypass] = useState(false);
  const [stream, setStream] = useState(false);
  const [apiKey, setApiKey] = useState(DEMO_KEY);
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<RunResult | null>(null);
  const [liveText, setLiveText] = useState("");
  const [history, setHistory] = useState<RunResult[]>([]);
  const counter = useRef(0);

  async function send() {
    if (!prompt.trim() || sending) return;
    setSending(true);
    setError(null);
    setLiveText("");
    const started = performance.now();
    try {
      const res = await fetch(`${API_URL}/v1/chat/completions`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${apiKey.trim()}`,
          "X-Cache-Bypass": bypass ? "true" : "false",
          "X-Cache-Threshold": String(threshold),
        },
        body: JSON.stringify({
          model,
          messages: [{ role: "user", content: prompt }],
          temperature,
          stream,
        }),
      });
      const cacheStatus = res.headers.get("X-Cache-Status") ?? "MISS";
      const similarity = res.headers.get("X-Cache-Similarity");
      const provider = res.headers.get("X-Provider-Used");
      const latencyHeader = res.headers.get("X-Latency-Ms");
      const costSavedHeader = res.headers.get("X-Cost-Saved-USD");
      const requestId = res.headers.get("X-Request-ID");

      if (!res.ok) {
        let detail = "";
        try {
          const body = (await res.json()) as { detail?: string; error?: { message?: string } | string };
          detail =
            body.detail ??
            (typeof body.error === "string" ? body.error : body.error?.message) ??
            "";
        } catch {
          detail = "";
        }
        throw new Error(`HTTP ${res.status}${detail ? `: ${detail}` : ""}`);
      }

      let content = "";
      let usage: RunResult["usage"] = null;

      if (stream && res.body) {
        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";
        for (;;) {
          const { done, value } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          const lines = buffer.split("\n");
          buffer = lines.pop() ?? "";
          for (const line of lines) {
            const trimmed = line.trim();
            if (!trimmed.startsWith("data:")) continue;
            const payload = trimmed.slice(5).trim();
            if (payload === "[DONE]") continue;
            try {
              const chunk = JSON.parse(payload) as {
                choices?: Array<{ delta?: { content?: string }; message?: { content?: string } }>;
                usage?: RunResult["usage"];
              };
              const delta =
                chunk.choices?.[0]?.delta?.content ??
                chunk.choices?.[0]?.message?.content ??
                "";
              if (delta) {
                content += delta;
                setLiveText(content);
              }
              if (chunk.usage) usage = chunk.usage;
            } catch {
              // ignore keep-alive / partial lines
            }
          }
        }
      } else {
        const body = (await res.json()) as {
          choices?: Array<{ message?: { content?: string } }>;
          usage?: RunResult["usage"];
        };
        content = body.choices?.[0]?.message?.content ?? "";
        usage = body.usage ?? null;
      }

      const run: RunResult = {
        id: ++counter.current,
        prompt,
        model,
        content,
        cacheStatus,
        similarity,
        provider,
        latencyMs: latencyHeader ? Number(latencyHeader) : Math.round(performance.now() - started),
        costSavedUsd: costSavedHeader ? Number(costSavedHeader) : null,
        requestId,
        usage,
        streamed: stream,
        at: new Date().toLocaleTimeString(),
      };
      setResult(run);
      setHistory((prev) => [run, ...prev].slice(0, 20));
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setSending(false);
    }
  }

  const badge = result ? statusBadge(result.cacheStatus, result.similarity) : null;

  return (
    <div>
      <PageHeader
        title="Playground"
        sub="Send the same prompt twice to see an L1 hit, then rephrase it to see an L2 semantic hit."
      />
      <div className="grid gap-3 lg:grid-cols-[380px_1fr]">
        <Card title="Request" testId="playground-form">
          <label className={labelCls} htmlFor="pg-prompt">Prompt</label>
          <textarea
            id="pg-prompt"
            data-testid="playground-prompt"
            rows={5}
            value={prompt}
            onChange={(e) => setPrompt(e.target.value)}
            className={`${inputCls} resize-y`}
            placeholder="Ask something…"
          />
          <div className="mt-4">
            <label className={labelCls} htmlFor="pg-model">Model</label>
            <select
              id="pg-model"
              data-testid="playground-model"
              value={model}
              onChange={(e) => setModel(e.target.value)}
              className={inputCls}
            >
              {MODELS.map((m) => (
                <option key={m} value={m}>{m}</option>
              ))}
            </select>
          </div>
          <div className="mt-4">
            <label className={labelCls} htmlFor="pg-temp">
              Temperature · <span data-testid="playground-temperature-value">{temperature.toFixed(1)}</span>
            </label>
            <input
              id="pg-temp"
              data-testid="playground-temperature"
              type="range" min={0} max={2} step={0.1}
              value={temperature}
              onChange={(e) => setTemperature(Number(e.target.value))}
              className="w-full"
            />
            <p className="text-[11px] text-zinc-600">Cache namespace uses round(temperature, 1).</p>
          </div>
          <div className="mt-4">
            <label className={labelCls} htmlFor="pg-threshold">
              L2 similarity threshold · <span data-testid="playground-threshold-value">{threshold.toFixed(2)}</span>
            </label>
            <input
              id="pg-threshold"
              data-testid="playground-threshold"
              type="range" min={0.5} max={1} step={0.01}
              value={threshold}
              onChange={(e) => setThreshold(Number(e.target.value))}
              className="w-full"
            />
          </div>
          <div className="mt-4 flex flex-wrap gap-5">
            <label className="flex cursor-pointer items-center gap-2 text-sm text-zinc-300">
              <input
                type="checkbox"
                data-testid="playground-bypass"
                checked={bypass}
                onChange={(e) => setBypass(e.target.checked)}
                className="h-4 w-4 accent-sky-500"
              />
              Bypass cache
            </label>
            <label className="flex cursor-pointer items-center gap-2 text-sm text-zinc-300">
              <input
                type="checkbox"
                data-testid="playground-stream"
                checked={stream}
                onChange={(e) => setStream(e.target.checked)}
                className="h-4 w-4 accent-sky-500"
              />
              Stream (SSE)
            </label>
          </div>
          <div className="mt-4">
            <label className={labelCls} htmlFor="pg-key">API key</label>
            <input
              id="pg-key"
              data-testid="playground-api-key"
              value={apiKey}
              onChange={(e) => setApiKey(e.target.value)}
              className={`${inputCls} font-mono text-xs`}
              autoComplete="off"
              spellCheck={false}
            />
          </div>
          <button
            type="button"
            data-testid="playground-send"
            disabled={sending || !prompt.trim()}
            onClick={() => void send()}
            className={`${btnPrimary} mt-5 w-full`}
          >
            {sending ? "Sending…" : "Send request"}
          </button>
        </Card>

        <div className="flex min-w-0 flex-col gap-3">
          {error ? <ErrorBanner message={error} testId="playground-error" /> : null}

          <Card title="Response" testId="playground-result-card">
            {sending && stream ? (
              <div data-testid="playground-streaming">
                <p className="mb-2 text-xs text-sky-400">Streaming…</p>
                <p className="whitespace-pre-wrap text-sm leading-relaxed text-zinc-100">
                  {liveText || "Waiting for first token…"}
                </p>
              </div>
            ) : result && badge ? (
              <div data-testid="playground-result">
                <div className="flex flex-wrap items-center gap-2">
                  <span
                    data-testid="cache-status"
                    data-status={result.cacheStatus}
                    className={`rounded-full border px-2.5 py-0.5 text-xs font-medium ${badge.cls}`}
                  >
                    {badge.label}
                  </span>
                  <span data-testid="result-latency" className="text-xs text-zinc-400">
                    {result.latencyMs !== null ? `${Math.round(result.latencyMs)} ms` : "—"}
                  </span>
                  <span data-testid="result-cost-saved" className="text-xs text-zinc-400">
                    saved {result.costSavedUsd !== null ? fmtUsd(result.costSavedUsd) : "—"}
                  </span>
                  <span data-testid="result-provider" className="text-xs text-zinc-400">
                    provider {result.provider ?? "—"}
                  </span>
                  <span className="text-xs text-zinc-500">{result.model}{result.streamed ? " · streamed" : ""}</span>
                </div>
                <p
                  data-testid="playground-result-text"
                  className="mt-3 whitespace-pre-wrap text-sm leading-relaxed text-zinc-100"
                >
                  {result.content || "(empty response)"}
                </p>
                <dl className="mt-4 grid grid-cols-2 gap-x-4 gap-y-1 border-t border-edge pt-3 text-xs text-zinc-500 sm:grid-cols-4">
                  <div>Request ID<br /><span className="break-all font-mono text-zinc-400">{result.requestId ?? "—"}</span></div>
                  <div>Prompt tokens<br /><span className="text-zinc-300">{result.usage?.prompt_tokens ?? "—"}</span></div>
                  <div>Completion tokens<br /><span className="text-zinc-300">{result.usage?.completion_tokens ?? "—"}</span></div>
                  <div>Total tokens<br /><span className="text-zinc-300">{result.usage?.total_tokens ?? "—"}</span></div>
                </dl>
              </div>
            ) : (
              <p data-testid="playground-empty" className="text-sm text-zinc-500">
                No request sent yet. The first send goes upstream and fills the cache;
                an identical repeat should come back as an L1 exact hit.
              </p>
            )}
          </Card>

          <Card title={`History (${history.length})`} testId="playground-history">
            {history.length === 0 ? (
              <p className="text-sm text-zinc-500">Runs from this session will be listed here, newest first.</p>
            ) : (
              <ul className="divide-y divide-edge/60">
                {history.map((h) => {
                  const b = statusBadge(h.cacheStatus, h.similarity);
                  return (
                    <li key={h.id} data-testid={`history-item-${h.id}`} className="flex flex-wrap items-center gap-x-3 gap-y-1 py-2.5 first:pt-0 last:pb-0">
                      <span className={`rounded-full border px-2 py-0.5 text-[11px] font-medium ${b.cls}`}>{b.label}</span>
                      <span className="min-w-0 flex-1 truncate text-sm text-zinc-300" title={h.prompt}>{h.prompt}</span>
                      <span className="text-xs tabular-nums text-zinc-500">
                        {h.latencyMs !== null ? `${Math.round(h.latencyMs)} ms` : "—"} · {h.at}
                      </span>
                      <button
                        type="button"
                        data-testid={`history-reuse-${h.id}`}
                        className="text-xs text-sky-400 hover:text-sky-300"
                        onClick={() => { setPrompt(h.prompt); setModel(h.model); }}
                      >
                        Reuse
                      </button>
                    </li>
                  );
                })}
              </ul>
            )}
          </Card>
        </div>
      </div>
    </div>
  );
}
