/**
 * Capture docs/screenshots/*.png from the REAL running stack.
 *
 * Prerequisites: backend on E2E_API_URL (default http://localhost:8000)
 * and frontend on E2E_BASE_URL (default http://localhost:3000), plus a
 * Playwright chromium build (`npx playwright install chromium`).
 * Data is seeded through the public API with a unique prompt, so the
 * captures show live backend state, not fixtures.
 *
 * Run from frontend/:  node capture-screenshots.mjs
 */
import { chromium } from "@playwright/test";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const BASE_URL = process.env.E2E_BASE_URL ?? "http://localhost:3000";
const API_URL = process.env.E2E_API_URL ?? "http://localhost:8000";
const DEMO_KEY = process.env.E2E_DEMO_KEY ?? "sk-demo-local-key-0001";
const outDir =
  process.env.SCREENSHOT_DIR ??
  path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../docs/screenshots");
fs.mkdirSync(outDir, { recursive: true });

const uniq = `shot${Date.now().toString(36)}`;
const prompt = `What is the capital of France? Reference ${uniq}.`;
const paraphrase = `What is the capital city of France? Reference ${uniq}.`;

async function chat(content) {
  const res = await fetch(`${API_URL}/v1/chat/completions`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${DEMO_KEY}`,
      "Content-Type": "application/json",
      "X-Cache-Threshold": "0.80",
    },
    body: JSON.stringify({ model: "mock-llm", messages: [{ role: "user", content }] }),
  });
  if (!res.ok) throw new Error(`seed chat failed: HTTP ${res.status}`);
  return res.headers.get("x-cache-status");
}

async function main() {
  const health = await fetch(`${API_URL}/health/live`).catch(() => null);
  if (!health?.ok) {
    console.error(`Backend not reachable at ${API_URL} — start the stack first.`);
    process.exit(1);
  }
  console.log("seed MISS ->", await chat(prompt));
  console.log("seed HIT-L1 ->", await chat(prompt));
  console.log("seed paraphrase ->", await chat(paraphrase));

  const browser = await chromium.launch();
  const pageErrors = [];
  const shot = async (name) => {
    const file = path.join(outDir, name);
    await page.screenshot({ path: file, fullPage: true });
    console.log("saved", file);
  };

  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  page.on("pageerror", (err) => pageErrors.push(String(err)));
  page.on("console", (msg) => {
    if (msg.type() === "error") console.error("console error:", msg.text());
  });

  await page.goto(`${BASE_URL}/`);
  await page.getByTestId("stat-total-requests").waitFor();
  await page.waitForTimeout(600);
  await shot("overview.png");

  await page.goto(`${BASE_URL}/playground`);
  await page.getByTestId("playground-prompt").fill(prompt);
  await page.getByTestId("playground-send").click();
  await page.getByTestId("cache-status").waitFor();
  await page.getByTestId("playground-threshold").fill("0.80");
  await page.getByTestId("playground-prompt").fill(paraphrase);
  await page.getByTestId("playground-send").click();
  await page.waitForFunction(
    () =>
      document.querySelector('[data-testid="cache-status"]')?.getAttribute("data-status") ===
      "HIT-L2",
  );
  await shot("playground-l2-hit.png");

  await page.goto(`${BASE_URL}/keys`);
  await page.getByTestId("keys-table").waitFor();
  await shot("keys.png");

  await page.goto(`${BASE_URL}/explorer`);
  await page.getByTestId("cache-entries-table").waitFor();
  await shot("explorer.png");

  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(`${BASE_URL}/`);
  await page.getByTestId("stat-total-requests").waitFor();
  await page.waitForTimeout(400);
  await shot("overview-mobile.png");

  await browser.close();
  if (pageErrors.length > 0) {
    console.error("page errors:", pageErrors);
    process.exit(1);
  }
  console.log("done");
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
