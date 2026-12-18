#!/usr/bin/env node
/**
 * Capture crisp, strictly synthetic Demo Mode screenshots of all 9 dashboard
 * tabs for README.md using Playwright against the isolated local harness.
 *
 * Zero personal data: resets the harness to `mode: "demo"` before capturing.
 */

import { spawn } from 'node:child_process';
import fs from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { chromium } from '@playwright/test';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const UI_DIR = path.resolve(__dirname, '..');
const REPO_ROOT = path.resolve(UI_DIR, '..');
const OUT_DIR = path.join(REPO_ROOT, 'assets', 'screenshots');

const HARNESS_HOST = '127.0.0.1';
const HARNESS_PORT = Number(process.env.FP_SCREENSHOT_PORT || 8765);
const HARNESS_URL = `http://${HARNESS_HOST}:${HARNESS_PORT}`;
const THEME = process.env.FP_SCREENSHOT_THEME === 'light' ? 'light' : 'dark';
const VIEWPORT = { width: 1360, height: 860 };

const TABS = [
  { id: 'overview', minCharts: 2 },
  { id: 'accounts', minCharts: 0 },
  { id: 'allocation', minCharts: 1 },
  { id: 'analyst', minCharts: 2 },
  { id: 'tax', minCharts: 0 },
  { id: 'spending', minCharts: 2 },
  { id: 'real_estate', minCharts: 0 },
  { id: 'planning', minCharts: 1 },
  { id: 'connections', minCharts: 0 },
];

const INVALID_TEXT_RE = /\b(?:NaN|Infinity|undefined)\b/;

async function isHarnessHealthy() {
  try {
    const res = await fetch(`${HARNESS_URL}/api/harness/health`);
    return res.ok;
  } catch {
    return false;
  }
}

async function waitForHarness(timeoutMs = 60_000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (await isHarnessHealthy()) return;
    await new Promise((r) => setTimeout(r, 400));
  }
  throw new Error(`Timed out waiting for harness at ${HARNESS_URL}`);
}

async function startHarnessIfNeeded() {
  if (await isHarnessHealthy()) {
    return null;
  }
  const child = spawn(
    'uv',
    [
      'run',
      '--directory',
      path.join(REPO_ROOT, 'server'),
      'financial-planner-harness',
      '--host',
      HARNESS_HOST,
      '--port',
      String(HARNESS_PORT),
      '--no-open',
    ],
    {
      cwd: UI_DIR,
      stdio: ['ignore', 'pipe', 'pipe'],
    },
  );
  child.stderr.on('data', (chunk) => {
    const line = String(chunk).trim();
    if (line) console.error(`[harness] ${line}`);
  });
  await waitForHarness();
  return child;
}

async function waitForCharts(frame, minCharts, timeoutMs = 15_000) {
  if (minCharts <= 0) return;
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const surfaces = frame.locator('svg.recharts-surface');
    const count = await surfaces.count();
    let rendered = 0;
    for (let i = 0; i < count; i += 1) {
      const box = await surfaces.nth(i).boundingBox();
      if (box && box.width > 100 && box.height > 80) {
        rendered += 1;
      }
    }
    if (rendered >= minCharts) return;
    await new Promise((r) => setTimeout(r, 250));
  }
  throw new Error(`Expected at least ${minCharts} rendered Recharts SVGs`);
}

async function main() {
  await fs.mkdir(OUT_DIR, { recursive: true });
  const harnessProc = await startHarnessIfNeeded();
  let browser;
  try {
    const resetRes = await fetch(`${HARNESS_URL}/api/harness/reset`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ mode: 'demo', seed_extras: true, ip_country: 'US' }),
    });
    if (!resetRes.ok) {
      throw new Error(`Harness reset failed (${resetRes.status}): ${await resetRes.text()}`);
    }

    browser = await chromium.launch();
    const context = await browser.newContext({
      viewport: VIEWPORT,
      deviceScaleFactor: 1,
      colorScheme: THEME,
    });
    const page = await context.newPage();

    await page.goto(`${HARNESS_URL}/?surface=global&theme=${THEME}&launch=push&tab=overview`);
    await page.waitForFunction(
      () => Boolean(window.__FP_HARNESS__ && window.__FP_HARNESS__.getState().initialized === true),
      undefined,
      { timeout: 15_000 },
    );

    // Fill the entire viewport with the dashboard iframe so screenshots have zero harness chrome.
    await page.addStyleTag({
      content: `
        #fp-app-frame {
          position: fixed !important;
          inset: 0 !important;
          width: 100vw !important;
          height: 100vh !important;
          max-width: none !important;
          max-height: none !important;
          border: none !important;
          border-radius: 0 !important;
          z-index: 99999 !important;
        }
      `,
    });

    const frame = page.frameLocator('#fp-app-frame');
    await frame.locator('.fp-shell').waitFor({ state: 'visible', timeout: 15_000 });

    for (const { id, minCharts } of TABS) {
      await frame.locator(`#fp-tab-${id}`).click();
      const panel = frame.locator(`#fp-panel-${id}`);
      await panel.waitFor({ state: 'visible', timeout: 15_000 });

      // Wait until loading placeholders clear
      await page.waitForTimeout(200);
      const deadline = Date.now() + 15_000;
      while (Date.now() < deadline) {
        const text = await panel.innerText();
        if (!/^Loading /m.test(text) && text.trim().length > 40) break;
        await page.waitForTimeout(200);
      }

      await waitForCharts(frame, minCharts);
      // Allow Recharts transitions & layout to settle completely
      await page.waitForTimeout(800);

      // Scroll iframe back to top before capturing
      await frame.locator('.fp-shell').evaluate((el) => {
        el.scrollTop = 0;
        window.scrollTo(0, 0);
      });
      await page.waitForTimeout(150);

      const visibleText = await panel.innerText();
      if (INVALID_TEXT_RE.test(visibleText)) {
        throw new Error(`Invalid NaN/Infinity/undefined rendered in tab "${id}"`);
      }

      const outPath = path.join(OUT_DIR, `${id}.png`);
      await page.locator('#fp-app-frame').screenshot({ path: outPath });
      const stat = await fs.stat(outPath);
      console.log(`Captured ${path.relative(REPO_ROOT, outPath)} (${Math.round(stat.size / 1024)} KB)`);
    }
  } finally {
    if (browser) await browser.close();
    if (harnessProc) {
      harnessProc.kill('SIGTERM');
    }
  }
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
