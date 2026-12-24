import { APIRequestContext, FrameLocator, Page, expect } from '@playwright/test';
import type { CurrencyCode, TabId } from '../src/types';

export interface HarnessToolCallEvent {
  name: string;
  arguments?: Record<string, unknown>;
  caller?: string;
  isError?: boolean;
  payloadBytes?: number;
  timestamp?: string;
}

export interface HarnessMessageEvent {
  role: string;
  text: string;
  timestamp?: string;
}

export interface HarnessModelContextEvent {
  text: string;
  timestamp?: string;
}

export interface HarnessOpenLinkEvent {
  url: string;
  timestamp?: string;
}

export interface HarnessSizeChangeEvent {
  width?: number;
  height?: number;
  timestamp?: string;
}

export interface HarnessState {
  initialized: boolean;
  surface: 'aux_pane' | 'global' | 'claude_inline';
  theme: 'light' | 'dark';
  launch: 'push' | 'pull';
  toolCalls: HarnessToolCallEvent[];
  messages: HarnessMessageEvent[];
  modelContexts: HarnessModelContextEvent[];
  openedLinks: HarnessOpenLinkEvent[];
  sizeChanges: HarnessSizeChangeEvent[];
}

interface HarnessWindowHandle {
  getState: () => HarnessState;
  setTheme: (theme: 'light' | 'dark') => void;
  clearEvents: () => void;
}

declare global {
  interface Window {
    __FP_HARNESS__?: HarnessWindowHandle;
  }
}

export interface StrictGuardHandle {
  errors: string[];
  assertClean: () => void;
}

export interface ResetHarnessOptions {
  mode?: 'demo' | 'empty_live';
  seed_extras?: boolean;
  ip_country?: string | null;
}

export interface MountDashboardOptions {
  surface?: 'aux_pane' | 'global' | 'claude_inline';
  theme?: 'light' | 'dark';
  launch?: 'push' | 'pull';
  tab?: TabId;
  currency?: CurrencyCode;
}

export interface MountedDashboard {
  frame: FrameLocator;
  getState: () => Promise<HarnessState>;
  setTheme: (theme: 'light' | 'dark') => Promise<void>;
  clearEvents: () => Promise<void>;
}

const INVALID_TEXT_TOKEN_RE = /\b(?:NaN|Infinity|undefined)\b/;

/**
 * Attach strict runtime guards to a Playwright Page so any console.error,
 * uncaught pageerror, CSP securitypolicyviolation (in host or sandboxed iframe),
 * or HTTP >= 400 response fails the test cleanly with diagnostic output.
 */
export async function attachStrictGuards(page: Page): Promise<StrictGuardHandle> {
  const errors: string[] = [];

  await page.addInitScript(() => {
    window.addEventListener('securitypolicyviolation', (ev: SecurityPolicyViolationEvent) => {
      console.error(
        `[CSP_VIOLATION] directive=${ev.violatedDirective} blocked=${ev.blockedURI || '(inline)'}`,
      );
    });
  });

  page.on('console', (msg) => {
    const text = msg.text();
    if (msg.type() === 'error' || text.includes('[CSP_VIOLATION]') || /Content Security Policy/i.test(text)) {
      errors.push(`console.${msg.type()}: ${text}`);
    }
  });

  page.on('pageerror', (err) => {
    errors.push(`pageerror: ${err.message}`);
  });

  page.on('response', (res) => {
    if (res.status() >= 400) {
      errors.push(`http ${res.status()}: ${res.request().method()} ${res.url()}`);
    }
  });

  return {
    errors,
    assertClean: () => {
      expect(errors, `Unexpected runtime/CSP/HTTP errors:\n${errors.join('\n')}`).toEqual([]);
    },
  };
}

export async function resetHarness(
  request: APIRequestContext,
  opts: ResetHarnessOptions = {},
): Promise<void> {
  const body: Record<string, unknown> = {
    mode: opts.mode ?? 'demo',
    seed_extras: opts.seed_extras ?? false,
  };
  if (opts.ip_country !== undefined) {
    body.ip_country = opts.ip_country;
  } else {
    body.ip_country = 'US';
  }
  const res = await request.post('/api/harness/reset', { data: body });
  expect(res.ok(), `POST /api/harness/reset failed with ${res.status()}: ${await res.text()}`).toBe(true);
}

export async function setVpnCountry(
  request: APIRequestContext,
  ipCountry: string | null,
): Promise<void> {
  const res = await request.post('/api/harness/config', {
    data: { ip_country: ipCountry },
  });
  expect(res.ok(), `POST /api/harness/config failed with ${res.status()}: ${await res.text()}`).toBe(true);
}

export async function mountDashboard(
  page: Page,
  opts: MountDashboardOptions = {},
): Promise<MountedDashboard> {
  const params = new URLSearchParams();
  params.set('surface', opts.surface ?? 'aux_pane');
  params.set('theme', opts.theme ?? 'light');
  params.set('launch', opts.launch ?? 'push');
  if (opts.tab) params.set('tab', opts.tab);
  if (opts.currency) params.set('currency', opts.currency);

  await page.goto(`/?${params.toString()}`);

  await page.waitForFunction(
    () => Boolean(window.__FP_HARNESS__ && window.__FP_HARNESS__.getState().initialized === true),
    undefined,
    { timeout: 15_000 },
  );

  const frame = page.frameLocator('#fp-app-frame');
  await expect(
    frame.locator(opts.surface === 'claude_inline' ? '.fp-inline-card' : '.fp-shell'),
  ).toBeVisible();

  return {
    frame,
    getState: async () =>
      page.evaluate(() => {
        if (!window.__FP_HARNESS__) {
          throw new Error('window.__FP_HARNESS__ is not defined');
        }
        return window.__FP_HARNESS__.getState();
      }),
    setTheme: async (theme) => {
      await page.evaluate((nextTheme) => {
        if (!window.__FP_HARNESS__) {
          throw new Error('window.__FP_HARNESS__ is not defined');
        }
        window.__FP_HARNESS__.setTheme(nextTheme);
      }, theme);
    },
    clearEvents: async () => {
      await page.evaluate(() => {
        window.__FP_HARNESS__?.clearEvents();
      });
    },
  };
}

export async function assertTabHealthy(
  frame: FrameLocator,
  tabId: TabId,
  opts: { allowAlert?: boolean } = {},
): Promise<void> {
  const tabBtn = frame.locator(`#fp-tab-${tabId}`);
  await expect(tabBtn).toHaveAttribute('aria-selected', 'true');

  const panel = frame.locator(`#fp-panel-${tabId}`);
  await expect(panel).toBeVisible();

  // Wait until any initial loading placeholder is replaced by real rendered content
  await expect(panel).not.toContainText(/^Loading /, { timeout: 15_000 });

  if (!opts.allowAlert) {
    await expect(panel.locator('[role="alert"]')).toHaveCount(0);
  }

  const visibleText = await panel.innerText();
  expect(
    visibleText,
    `Invalid NaN/Infinity/undefined leaked into #fp-panel-${tabId}:\n${visibleText}`,
  ).not.toMatch(INVALID_TEXT_TOKEN_RE);
}

/**
 * Verifies at least `minCount` Recharts `<svg class="recharts-surface">` elements
 * have real rendered bounding boxes (width > 100 && height > 80), ignoring small
 * legend swatch SVGs.
 */
export async function assertRechartsRendered(
  frame: FrameLocator,
  minCount: number,
): Promise<void> {
  await expect
    .poll(
      async () => {
        const surfaces = frame.locator('svg.recharts-surface');
        const count = await surfaces.count();
        let renderedCharts = 0;
        for (let i = 0; i < count; i += 1) {
          const box = await surfaces.nth(i).boundingBox();
          if (box && box.width > 100 && box.height > 80) {
            renderedCharts += 1;
          }
        }
        return renderedCharts;
      },
      {
        message: `Expected at least ${minCount} rendered Recharts SVG chart(s) with width > 100 and height > 80`,
        timeout: 15_000,
      },
    )
    .toBeGreaterThanOrEqual(minCount);
}
