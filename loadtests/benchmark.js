// k6 mixed-traffic benchmark for the LLM semantic cache gateway.
//
// Traffic mix (per iteration, chosen at random):
//   30% exact repeats   -> should be HIT-L1 after warm-up
//   30% paraphrases     -> should be HIT-L2 (embedding cosine >= threshold)
//   40% unique prompts  -> should be MISS and populate the cache
//
// setup() warms the cache with the exact-repeat prompts and the base form
// of each paraphrase pair, so hit rates during the run are meaningful.
// A separate low-rate scenario toggles mock-provider chaos mode mid-test
// (default: on at t=90s for 20s) to exercise circuit-breaker failover
// under load; set CHAOS=false to disable it. teardown() always turns
// chaos back off, even if the run is interrupted.
//
// Usage:
//   k6 run loadtests/benchmark.js
//   BASE_URL=http://localhost:8000 API_KEY=sk-demo-local-key-0001 \
//     ADMIN_TOKEN=dev-admin-token k6 run loadtests/benchmark.js
//
// The Python benchmark harness maintained alongside this file covers
// environments without k6; this script is the canonical load test.

import http from 'k6/http';
import { check, sleep } from 'k6';
import { Counter, Rate, Trend } from 'k6/metrics';

const BASE_URL = __ENV.BASE_URL || 'http://localhost:8000';
const API_KEY = __ENV.API_KEY || 'sk-demo-local-key-0001';
const ADMIN_TOKEN = __ENV.ADMIN_TOKEN || 'dev-admin-token';
const MODEL = __ENV.MODEL || 'mock-llm';
const CHAOS_ENABLED = (__ENV.CHAOS || 'true') !== 'false';
const CHAOS_START = __ENV.CHAOS_START || '90s';
const CHAOS_SECONDS = parseInt(__ENV.CHAOS_SECONDS || '20', 10);

// Custom metrics, tagged by the gateway's X-Cache-Status response header.
const cacheStatus = new Counter('gateway_cache_status_total');
const cacheHitRate = new Rate('gateway_cache_hit_rate');
const latencyByStatus = new Trend('gateway_latency_ms_by_status', true);
const costSaved = new Counter('gateway_cost_saved_usd_total');
const trafficKind = new Counter('gateway_traffic_kind_total');

export const options = {
  scenarios: {
    traffic: {
      executor: 'ramping-vus',
      exec: 'traffic',
      startVUs: 0,
      stages: [
        { duration: '30s', target: 10 }, // ramp up
        { duration: '1m', target: 50 }, // ramp to peak
        { duration: '1m', target: 50 }, // hold peak (chaos fires here)
        { duration: '30s', target: 0 }, // ramp down
      ],
      gracefulRampDown: '10s',
    },
    chaos_toggle: {
      executor: 'per-vu-iterations',
      exec: 'toggleChaos',
      vus: 1,
      iterations: 1,
      startTime: CHAOS_START,
      maxDuration: '2m',
    },
  },
  thresholds: {
    // Overall health of the traffic scenario.
    'http_req_failed{scenario:traffic}': ['rate<0.01'],
    'http_req_duration{scenario:traffic}': ['p(95)<2000', 'p(99)<5000'],
    checks: ['rate>0.99'],
    // 30% exact repeats must hit L1; paraphrases should mostly hit L2.
    // A 0.35 floor leaves room for paraphrase misses while still catching
    // a broken cache (which would sit near 0).
    gateway_cache_hit_rate: ['rate>0.35'],
  },
};

// Prompts repeated verbatim: the L1 (exact-hash) workload.
const EXACT_PROMPTS = [
  'What is the capital of France?',
  'Explain photosynthesis in one paragraph.',
  'Write a haiku about autumn leaves.',
  'What are the primary colors?',
  'How does a binary search tree work?',
  'Summarize the water cycle.',
  'What is the boiling point of water at sea level?',
  'List three benefits of regular exercise.',
  'What does HTTP stand for?',
  'Explain the difference between a stack and a queue.',
];

// Base prompt (warmed in setup) plus paraphrases that should land in L2.
const PARAPHRASE_GROUPS = [
  {
    base: 'How do I reset my password?',
    variants: [
      'I forgot my password, how can I reset it?',
      'What are the steps to change my account password?',
      'Can you tell me how to recover access if I lost my password?',
    ],
  },
  {
    base: 'What is machine learning?',
    variants: [
      'Explain machine learning in simple terms.',
      'Can you describe what machine learning means?',
      'Give me an overview of machine learning.',
    ],
  },
  {
    base: 'How long does shipping take?',
    variants: [
      'When will my order arrive?',
      'What is the typical delivery time for orders?',
      'How many days until my package is delivered?',
    ],
  },
  {
    base: 'Tell me a short joke about programmers.',
    variants: [
      'Share a quick programming joke.',
      'Do you know a funny joke about software developers?',
      'Give me a brief joke for coders.',
    ],
  },
  {
    base: 'What are good tips for staying productive?',
    variants: [
      'How can I be more productive at work?',
      'Share some advice for improving productivity.',
      'What habits help people get more done?',
    ],
  },
];

const UNIQUE_TOPICS = [
  'volcanoes', 'the Roman Empire', 'jazz history', 'deep sea fish',
  'solar eclipses', 'ancient maps', 'beekeeping', 'glacier formation',
  'the printing press', 'coral reefs', 'black holes', 'origami',
  'the Silk Road', 'penguins', 'volcanic islands', 'telescopes',
  'the human brain', 'rainforests', 'lighthouses', 'comets',
];

// Random concept words mixed into unique prompts so that two "unique"
// prompts about the same topic are not near-duplicates of each other
// (which would turn them into accidental L2 hits).
const CONCEPT_WORDS = [
  'harbor', 'meadow', 'cipher', 'lantern', 'quarry', 'velvet', 'orchard',
  'compass', 'timber', 'saffron', 'glacier', 'marble', 'willow', 'cinder',
  'harvest', 'pinnacle', 'lagoon', 'mosaic', 'thicket', 'beacon',
  'caravan', 'delta', 'ember', 'fjord', 'granite', 'horizon', 'inkwell',
  'juniper', 'keepsake', 'labyrinth', 'meridian', 'nectar', 'obsidian',
  'prairie', 'quartz', 'ridgeline', 'solstice', 'tundra', 'umbra',
  'vineyard', 'waterfall', 'yonder', 'zephyr', 'anchor', 'basalt',
  'cobalt', 'dune', 'estuary', 'flint', 'grove', 'hollow',
];

function randomConcepts(count) {
  const picked = [];
  while (picked.length < count) {
    const word =
      CONCEPT_WORDS[Math.floor(Math.random() * CONCEPT_WORDS.length)];
    if (!picked.includes(word)) {
      picked.push(word);
    }
  }
  return picked.join(', ');
}

function chat(prompt) {
  return http.post(
    `${BASE_URL}/v1/chat/completions`,
    JSON.stringify({
      model: MODEL,
      messages: [{ role: 'user', content: prompt }],
      temperature: 0.2,
    }),
    {
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${API_KEY}`,
      },
      tags: { name: 'chat-completions' },
    },
  );
}

function setChaos(enabled) {
  return http.post(
    `${BASE_URL}/admin/providers/mock/chaos`,
    JSON.stringify({ enabled: enabled }),
    {
      headers: {
        'Content-Type': 'application/json',
        'X-Admin-Token': ADMIN_TOKEN,
      },
      tags: { name: 'admin-chaos' },
    },
  );
}

export function setup() {
  // Warm L1 with every exact-repeat prompt and L2 with each paraphrase
  // base, so the measured run reflects steady-state cache behavior.
  for (const prompt of EXACT_PROMPTS) {
    const res = chat(prompt);
    check(res, { 'warm-up exact prompt ok': (r) => r.status === 200 });
  }
  for (const group of PARAPHRASE_GROUPS) {
    const res = chat(group.base);
    check(res, { 'warm-up paraphrase base ok': (r) => r.status === 200 });
  }
  return { warmedAt: Date.now() };
}

export function traffic() {
  const roll = Math.random();
  let kind;
  let prompt;

  if (roll < 0.3) {
    kind = 'exact-repeat';
    prompt = EXACT_PROMPTS[Math.floor(Math.random() * EXACT_PROMPTS.length)];
  } else if (roll < 0.6) {
    kind = 'paraphrase';
    const group =
      PARAPHRASE_GROUPS[Math.floor(Math.random() * PARAPHRASE_GROUPS.length)];
    prompt =
      group.variants[Math.floor(Math.random() * group.variants.length)];
  } else {
    kind = 'unique';
    const topic =
      UNIQUE_TOPICS[Math.floor(Math.random() * UNIQUE_TOPICS.length)];
    // VU + iteration + timestamp make each prompt genuinely unique, so
    // these exercise the MISS path and cache population.
    prompt =
      `Write a two-sentence fact about ${topic}, weaving in these ` +
      `concepts: ${randomConcepts(6)} ` +
      `(request ${__VU}-${__ITER}-${Date.now()}).`;
  }

  trafficKind.add(1, { kind: kind });

  const res = chat(prompt);
  const status = res.headers['X-Cache-Status'] || 'UNKNOWN';
  const latencyMs = parseFloat(res.headers['X-Latency-Ms'] || '0');
  const savedUsd = parseFloat(res.headers['X-Cost-Saved-Usd'] || '0');

  cacheStatus.add(1, { status: status, kind: kind });
  cacheHitRate.add(status === 'HIT-L1' || status === 'HIT-L2');
  if (latencyMs > 0) {
    latencyByStatus.add(latencyMs, { status: status });
  }
  if (savedUsd > 0) {
    costSaved.add(savedUsd);
  }

  check(res, {
    'status is 200': (r) => r.status === 200,
    'cache status header present': () => status !== 'UNKNOWN',
    'exact repeat hits L1': () => kind !== 'exact-repeat' || status === 'HIT-L1',
    'unique prompt misses': () => kind !== 'unique' || status === 'MISS',
  });

  sleep(0.1 + Math.random() * 0.4);
}

export function toggleChaos() {
  if (!CHAOS_ENABLED) {
    console.log('Chaos toggle disabled via CHAOS=false; skipping.');
    return;
  }
  console.log(`Enabling mock provider chaos for ${CHAOS_SECONDS}s`);
  const on = setChaos(true);
  check(on, { 'chaos enabled': (r) => r.status === 200 });
  sleep(CHAOS_SECONDS);
  const off = setChaos(false);
  check(off, { 'chaos disabled': (r) => r.status === 200 });
  console.log('Mock provider chaos disabled');
}

export function teardown() {
  // Safety net: never leave chaos mode on after a benchmark run.
  if (CHAOS_ENABLED) {
    setChaos(false);
  }
}
