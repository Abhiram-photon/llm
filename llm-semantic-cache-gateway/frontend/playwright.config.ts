import { defineConfig, devices } from "@playwright/test";

/**
 * E2E tests run against a REAL stack (no mocks):
 *   backend  http://localhost:8000  (uvicorn app.main:app)
 *   frontend http://localhost:3000  (next dev / next start)
 *
 * By default the servers are expected to already be running (the
 * coordinator / CI starts them). Set E2E_START_STACK=1 to have Playwright
 * start both itself (reusing anything already listening).
 *
 * Overrides: E2E_BASE_URL, E2E_API_URL, E2E_ADMIN_TOKEN.
 */
const startStack = process.env.E2E_START_STACK === "1";

export default defineConfig({
  testDir: "./e2e",
  timeout: 60_000,
  expect: { timeout: 15_000 },
  // Tests share one backend (cache, chaos flags, analytics counters),
  // so they must not run in parallel against each other.
  workers: 1,
  fullyParallel: false,
  reporter: [["list"]],
  use: {
    baseURL: process.env.E2E_BASE_URL ?? "http://localhost:3000",
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
  },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
  webServer: startStack
    ? [
        {
          command:
            "cd ../backend && DATABASE_URL=sqlite+aiosqlite:////tmp/gateway-e2e.db " +
            "MOCK_LATENCY_MS=20 .venv/bin/uvicorn app.main:app --port 8000",
          url: "http://localhost:8000/health/live",
          reuseExistingServer: true,
          timeout: 60_000,
        },
        {
          command: "npm run dev",
          url: "http://localhost:3000",
          reuseExistingServer: true,
          timeout: 120_000,
        },
      ]
    : undefined,
});
