import { defineConfig, devices } from '@playwright/test';

const HARNESS_URL = 'http://127.0.0.1:8765';

export default defineConfig({
  testDir: './e2e',
  outputDir: './test-results',
  fullyParallel: false,
  workers: 1,
  retries: process.env.CI ? 1 : 0,
  timeout: 60_000,
  expect: {
    timeout: 15_000,
  },
  reporter: [['list'], ['html', { outputFolder: 'playwright-report', open: 'never' }]],
  use: {
    baseURL: HARNESS_URL,
    viewport: { width: 1280, height: 900 },
    screenshot: 'only-on-failure',
    trace: 'retain-on-failure',
  },
  projects: [
    {
      name: 'chromium',
      use: {
        ...devices['Desktop Chrome'],
        viewport: { width: 1280, height: 900 },
      },
    },
  ],
  webServer: {
    command: 'uv run --directory ../server financial-planner-harness --host 127.0.0.1 --port 8765 --no-open',
    url: `${HARNESS_URL}/api/harness/health`,
    reuseExistingServer: !process.env.CI,
    timeout: 60_000,
  },
});
