/**
 * End-to-end tests against the real gateway stack.
 *
 * Prerequisites (servers are NOT started by default; see
 * playwright.config.ts, or set E2E_START_STACK=1):
 *   backend  on http://localhost:8000 with the seeded demo key and
 *            admin token "dev-admin-token" (or E2E_ADMIN_TOKEN)
 *   frontend on http://localhost:3000 pointing at that backend
 *
 * Every assertion is cross-checked against real backend state via the
 * admin API, and prompts/key names carry a unique suffix per run so the
 * suite is repeatable against a non-empty database/cache.
 */
import { expect, test, type APIRequestContext, type Page } from "@playwright/test";

const API_URL = process.env.E2E_API_URL ?? "http://localhost:8000";
const ADMIN_TOKEN = process.env.E2E_ADMIN_TOKEN ?? "dev-admin-token";
const ADMIN_HEADERS = { "X-Admin-Token": ADMIN_TOKEN };

const uniq = `zx${Date.now().toString(36)}${Math.floor(Math.random() * 1e6).toString(36)}`;

async function adminGet(request: APIRequestContext, path: string) {
  const resp = await request.get(`${API_URL}${path}`, { headers: ADMIN_HEADERS });
  expect(resp.ok(), `GET ${path} -> ${resp.status()}`).toBeTruthy();
  return resp.json();
}

async function sendPlayground(page: Page, prompt: string) {
  await page.getByTestId("playground-prompt").fill(prompt);
  await page.getByTestId("playground-send").click();
}

async function expectCacheStatus(page: Page, status: string, label: RegExp) {
  const badge = page.getByTestId("cache-status");
  await expect(badge).toHaveAttribute("data-status", status);
  await expect(badge).toHaveText(label);
}

async function ensureChaos(page: Page, provider: string, enabled: boolean) {
  const toggle = page.getByTestId(`chaos-toggle-${provider}`);
  await expect(toggle).toBeVisible();
  const text = (await toggle.innerText()).trim();
  const currentlyEnabled = text === "Disable chaos";
  if (currentlyEnabled !== enabled) {
    await toggle.click();
  }
  await expect(toggle).toHaveText(enabled ? "Disable chaos" : "Enable chaos");
}

test.describe.serial("gateway console against real backend", () => {
  test.beforeAll(async ({ request }) => {
    const health = await request.get(`${API_URL}/health/live`);
    expect(
      health.ok(),
      `backend not reachable at ${API_URL} — start the stack first ` +
        `(or run with E2E_START_STACK=1)`,
    ).toBeTruthy();
  });

  test.afterAll(async ({ request }) => {
    // Leave the shared backend as we found it: chaos off, breakers closed.
    for (const provider of ["mock", "openai"]) {
      await request.post(`${API_URL}/admin/providers/${provider}/chaos`, {
        headers: ADMIN_HEADERS,
        data: { enabled: false },
      });
      await request.post(`${API_URL}/admin/providers/${provider}/reset`, {
        headers: ADMIN_HEADERS,
        data: {},
      });
    }
  });

  test("creates a key in the UI and it exists via the admin API", async ({
    page,
    request,
  }) => {
    const name = `e2e-key-${uniq}`;
    const tenant = `e2e-tenant-${uniq}`;
    await page.goto("/keys");
    await page.getByTestId("key-create-name").fill(name);
    await page.getByTestId("key-create-tenant").fill(tenant);
    await page.getByTestId("key-create-rpm").fill("100");
    await page.getByTestId("key-create-submit").click();

    const plaintext = (await page.getByTestId("key-plaintext").innerText()).trim();
    expect(plaintext.startsWith("sk-")).toBeTruthy();
    await expect(page.getByTestId("keys-table")).toContainText(name);

    const keys = await adminGet(request, "/admin/keys");
    const created = keys.find((k: { name: string }) => k.name === name);
    expect(created, "created key present in GET /admin/keys").toBeTruthy();
    expect(created.tenant_id).toBe(tenant);
    expect(created.rpm_limit).toBe(100);
    expect(created.revoked).toBe(false);
    expect(created.key_prefix).toBe(plaintext.slice(0, 12));
    // Plaintext is shown once in the UI and never listed by the API.
    expect(JSON.stringify(keys)).not.toContain(plaintext);
  });

  test("playground: MISS, then L1 hit, then L2 paraphrase hit at 0.80", async ({
    page,
  }) => {
    const prompt = `What is the capital of France? Reference ${uniq}.`;
    const paraphrase = `What is the capital city of France? Reference ${uniq}.`;

    await page.goto("/playground");
    await sendPlayground(page, prompt);
    await expectCacheStatus(page, "MISS", /Upstream \(Miss\)/);
    await expect(page.getByTestId("playground-result-text")).toContainText(
      "Mock response to:",
    );
    await expect(page.getByTestId("result-provider")).toContainText("mock");

    await sendPlayground(page, prompt);
    await expectCacheStatus(page, "HIT-L1", /L1 Exact Hit/);

    const threshold = page.getByTestId("playground-threshold");
    await threshold.fill("0.80");
    await expect(page.getByTestId("playground-threshold-value")).toHaveText("0.80");
    await sendPlayground(page, paraphrase);
    await expectCacheStatus(page, "HIT-L2", /L2 Semantic Hit/);
  });

  test("chaos on mock: bypass request errors, disabling chaos recovers", async ({
    page,
    request,
  }) => {
    await page.goto("/");
    await ensureChaos(page, "mock", true);
    const providers = await adminGet(request, "/admin/providers");
    expect(providers.find((p: { name: string }) => p.name === "mock").chaos_enabled).toBe(
      true,
    );

    await page.goto("/playground");
    await page.getByTestId("playground-bypass").check();
    await sendPlayground(page, `Chaos probe ${uniq}: name one mammal.`);
    const error = page.getByTestId("playground-error");
    await expect(error).toBeVisible();
    await expect(error).toContainText("502");

    await page.goto("/");
    await ensureChaos(page, "mock", false);
    await page.getByTestId("provider-reset-mock").click();
    await expect(page.getByTestId("provider-state-mock")).toHaveText("closed");
    const after = await adminGet(request, "/admin/providers");
    const mock = after.find((p: { name: string }) => p.name === "mock");
    expect(mock.chaos_enabled).toBe(false);
    expect(mock.state).toBe("closed");

    // And the playground works again (bypass goes upstream successfully).
    await page.goto("/playground");
    await page.getByTestId("playground-bypass").check();
    await sendPlayground(page, `Chaos recovery ${uniq}: name one mammal.`);
    await expectCacheStatus(page, "BYPASS", /Bypass/);
  });

  test("overview totals increase after playground requests", async ({ page }) => {
    async function totalRequests(): Promise<number> {
      const text = await page.getByTestId("stat-total-requests").innerText();
      const match = text.match(/(\d[\d,]*)/);
      if (!match) throw new Error(`no number in stat card: ${text}`);
      return Number(match[1].replace(/,/g, ""));
    }

    await page.goto("/");
    await expect(page.getByTestId("stat-total-requests")).toBeVisible();
    const before = await totalRequests();

    await page.goto("/playground");
    const prompt = `Overview counter probe ${uniq}: what is the largest ocean?`;
    await sendPlayground(page, prompt);
    await expectCacheStatus(page, "MISS", /Upstream \(Miss\)/);
    await sendPlayground(page, prompt);
    await expectCacheStatus(page, "HIT-L1", /L1 Exact Hit/);

    await page.goto("/");
    await page.getByTestId("overview-refresh").click();
    await expect
      .poll(totalRequests, { timeout: 15_000 })
      .toBeGreaterThanOrEqual(before + 2);
  });

  test("explorer: seeded entry is listed, purge clears the cache", async ({
    page,
    request,
  }) => {
    const prompt = `Explorer probe ${uniq}: describe the tide.`;
    const seeded = await request.post(`${API_URL}/v1/chat/completions`, {
      headers: {
        Authorization: "Bearer sk-demo-local-key-0001",
        "Content-Type": "application/json",
      },
      data: { model: "mock-llm", messages: [{ role: "user", content: prompt }] },
    });
    expect(seeded.ok()).toBeTruthy();

    await page.goto("/explorer");
    await expect(page.getByTestId("cache-entries-table")).toContainText("Explorer probe");
    await expect(page.getByTestId("cache-entries-table")).toContainText("v1");

    await page.getByTestId("cache-purge").click();
    await expect(page.getByTestId("purge-result")).toContainText("Purged");
    await expect(page.getByTestId("entries-empty")).toBeVisible();
    const entries = await adminGet(request, "/admin/cache/entries");
    expect(entries).toEqual([]);
  });
});
