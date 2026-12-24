"""Async Python load harness (k6 equivalent: loadtests/benchmark.js).

Mixed traffic: 30% exact repeats, 30% semantic paraphrases, 40% unique.
Usage: python loadtests/benchmark.py [--base http://localhost:8000]
       [--requests 600] [--concurrency 20] [--out docs/benchmark_results.json]
Requires: httpx (backend venv). Records only measured values.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import pathlib
import statistics
import time
from collections import defaultdict

import httpx

SEED_PROMPTS = [
    "What is the capital of France?",
    "Explain photosynthesis in one sentence.",
    "How does a binary search tree work?",
    "What are the benefits of regular exercise?",
    "Summarize the plot of Hamlet briefly.",
    "What is the boiling point of water at sea level?",
    "How do I make a cup of tea?",
    "What causes the seasons on Earth?",
    "Define recursion in programming.",
    "What is the speed of light in vacuum?",
]
PARAPHRASES = [
    "What is the capital city of France?",
    "Explain photosynthesis in a single sentence.",
    "How does a binary search tree operate?",
    "What are benefits of exercising regularly?",
    "Briefly summarize the plot of Hamlet.",
    "What is water's boiling point at sea level?",
    "How do I make a cup of tea please?",
    "What causes seasons on Earth?",
    "Define recursion in computer programming.",
    "What is the speed of light in a vacuum?",
]


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, round((pct / 100.0) * (len(ordered) - 1)))
    return round(ordered[idx], 2)


async def main() -> tuple[str, dict]:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://localhost:8000")
    parser.add_argument("--requests", type=int, default=600)
    parser.add_argument("--concurrency", type=int, default=20)
    parser.add_argument("--key", default="sk-demo-local-key-0001")
    parser.add_argument("--out", default="docs/benchmark_results.json")
    args = parser.parse_args()

    headers = {"Authorization": f"Bearer {args.key}"}
    admin = {"X-Admin-Token": "dev-admin-token"}
    latencies: dict[str, list[float]] = defaultdict(list)
    statuses: dict[str, int] = defaultdict(int)
    errors = 0
    cost_saved = 0.0
    sem = asyncio.Semaphore(args.concurrency)

    async with httpx.AsyncClient(base_url=args.base, timeout=30.0, trust_env=False) as client:
        # Dedicated high-limit key so the demo key's 120 RPM cap does not
        # distort the measurement; purge for a clean cache.
        created = await client.post(
            "/admin/keys", headers=admin,
            json={"name": "benchmark", "tenant_id": "benchmark",
                  "rpm_limit": 100000, "tpm_limit": 100000000,
                  "daily_usd_budget": 10000.0},
        )
        if created.status_code == 200:
            headers = {"Authorization": f"Bearer {created.json()['api_key']}"}
        await client.post("/admin/cache/purge", headers=admin, json={})
        # Warm the cache with seed prompts (not counted).
        for prompt in SEED_PROMPTS:
            await client.post(
                "/v1/chat/completions",
                headers=headers,
                json={"model": "mock-llm",
                      "messages": [{"role": "user", "content": prompt}]},
            )

        async def one(i: int) -> None:
            nonlocal errors, cost_saved
            bucket = i % 10
            if bucket < 3:
                prompt = SEED_PROMPTS[i % len(SEED_PROMPTS)]
            elif bucket < 6:
                prompt = PARAPHRASES[i % len(PARAPHRASES)]
            else:
                prompt = f"Unique question number {i}: describe topic {i} in detail."
            extra = {"X-Cache-Threshold": "0.80"}
            async with sem:
                start = time.perf_counter()
                try:
                    resp = await client.post(
                        "/v1/chat/completions",
                        headers={**headers, **extra},
                        json={"model": "mock-llm",
                              "messages": [{"role": "user", "content": prompt}]},
                    )
                    elapsed = (time.perf_counter() - start) * 1000.0
                    if resp.status_code != 200:
                        errors += 1
                        return
                    status = resp.headers.get("x-cache-status", "UNKNOWN")
                    statuses[status] += 1
                    latencies[status].append(elapsed)
                    cost_saved += float(resp.headers.get("x-cost-saved-usd", "0"))
                except httpx.HTTPError:
                    errors += 1

        start_all = time.perf_counter()
        await asyncio.gather(*(one(i) for i in range(args.requests)))
        wall = time.perf_counter() - start_all

    total_ok = sum(statuses.values())
    hits = statuses.get("HIT-L1", 0) + statuses.get("HIT-L2", 0)
    result = {
        "requests": args.requests,
        "concurrency": args.concurrency,
        "wall_seconds": round(wall, 2),
        "rps": round(args.requests / wall, 1) if wall else 0,
        "errors": errors,
        "error_rate_pct": round(100.0 * errors / args.requests, 2),
        "status_counts": dict(statuses),
        "hit_ratio_pct": round(100.0 * hits / total_ok, 1) if total_ok else 0,
        "cost_saved_usd": round(cost_saved, 6),
        "latency_ms": {
            layer: {
                "count": len(vals),
                "p50": percentile(vals, 50),
                "p95": percentile(vals, 95),
                "p99": percentile(vals, 99),
                "mean": round(statistics.fmean(vals), 2) if vals else 0,
            }
            for layer, vals in sorted(latencies.items())
        },
        "mix": "30% exact repeats, 30% paraphrases (threshold 0.80), 40% unique",
        "provider": "mock (local, $0)",
    }
    print(json.dumps(result, indent=2))
    return args.out, result


if __name__ == "__main__":
    out_path, bench_result = asyncio.run(main())
    pathlib.Path(out_path).write_text(json.dumps(bench_result, indent=2), encoding="utf-8")
